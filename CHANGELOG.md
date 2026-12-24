# Cambios

## 1.3.1 (2026-12-24)

- **Arreglado el listado duplicado en `/descargar` cuando `/compartir` está en un NAS Synology**:
  se ignoran `@eaDir` (los stream indexados `…@SynoEAStream` que crea DSM), los ficheros y carpetas
  ocultos y `#recycle`; esas rutas tampoco se pueden pedir por nombre en `/api/download`. Antes cada
  episodio salía dos veces: el `.mkv` y su `@SynoEAStream` de 173 bytes. Prueba nueva en
  `tests/test_list_shared.py`.

## 1.3.0 (2026-12-24)

- **Panel de administración web en `/admin` (opcional)**: lo mismo que hasta ahora solo se podía
  hacer desde Telegram —ver las credenciales web, generar usuario, contraseña o ambos
  aleatorios, ponerlos a mano con las mismas reglas y configurar qué pasa con las subidas a
  medias al parar el contenedor— desde la web, con login propio. Pensado para quien no quiere
  usar Telegram; el registro del chat con `/start` sigue siendo solo por Telegram.
- Se configura en el docker compose: `ADMIN_PANEL_ENABLED=1` lo enciende y solo entonces son
  obligatorios `ADMIN_USERNAME` y `ADMIN_PASSWORD` (si faltan, el contenedor no arranca y el
  log dice qué falta, sin imprimir valores). Con el panel apagado (por defecto), `/admin`
  responde `404` y no hacen falta credenciales de administración.
- Seguridad del panel: sesión separada de la web y solo en memoria (cookie `HttpOnly`,
  `SameSite=Strict`, `Secure` si hay HTTPS, 12 h; reiniciar lo cierra), comparación en tiempo
  constante, límite de intentos por IP propio y token CSRF además de `Origin`/`Referer` en
  cada acción. Al cambiar credenciales desde el panel se cierran las sesiones web y se
  invalidan las subidas reanudables anteriores, igual que desde Telegram.
- Pruebas nuevas en `tests/` (`python3 -m unittest discover -s tests -v`), sin dependencias.
- Corregidos dos `500` del panel: uno si la sesión caduca o se cierra entre la comprobación y la
  lectura del estado (ahora `401`), y otro con `X-CSRF-Token` no ASCII (ahora `403`). Las sesiones
  admin caducadas se podan al iniciar una sesión nueva.

## 1.2.0 (2026-12-23)

- **Imagen publicada en GHCR**: cada tag `vX.Y.Z` construye y publica
  `ghcr.io/samueljimenezcampillo/easy-file-share` para `amd64` y `arm64` (etiquetas `X.Y.Z` y
  `latest`), con etiquetas OCI (`version`, `revision`, `created`, `source`…). El workflow falla si
  el tag no coincide con `VERSION` en `app.py`.
- **Actualización automática**: `docker-compose.example.yml` usa la imagen publicada con
  `TAG` (por defecto `latest`), lista para que `docker-controller-bot` (o Watchtower/Diun) la
  actualice sola sin reconstruir.

## 1.1.2 (2026-12-23)

- **Solo `/password`**: se quitan los alias (`/pass`, `/clave`, `/contrasena`, `/contraseña` y
  `/contrase`). Cualquier otro comando responde «No conozco ese comando».

## 1.1.1 (2026-12-23)

- **Ayuda del bot**: la línea de `/password` recomendaba `/contraseña`, pero Telegram corta los
  comandos en la «ñ»: el enlace azul enviaba `/contrase` y el bot respondía «No conozco ese comando».
  La ayuda ahora solo muestra `/password` (sin alias con eñe que Telegram parta) y el bot sigue
  aceptando `/contrase`, `/clave` y `/contrasena`.

## 1.1.0 (2026-12-23)

- **Cola de subidas en el navegador, de 3 en 3**: los ficheros en cola no llaman al servidor hasta
  que les toca; «En cola (4.º)», pausar libera el hueco, reanudar entra delante, y botones
  «Pausar todas», «Reanudar todas» y «Cancelar cola». Quitar de la cola lo que aún no ha empezado
  no llama al servidor; cancelar una pausada con parcial borra también lo enviado. Un fallo libera
  su hueco y no para al resto.
- **Telegram con un solo bot**: `TG_TOKEN` sirve para los avisos y para los comandos. Se eliminan
  `BOT_TOKEN`, `BOT_CHATS` y `TG_CHAT`; el primer chat privado que manda `/start` al bot queda
  registrado en `data/config.json` (`tg_chat`) como destino de avisos y único chat autorizado. Los
  mensajes anteriores al arranque se descartan; si al actualizar existe la antigua `TG_CHAT`, se
  migra una sola vez. Si `config.json` está corrupto no se registra ningún chat.

## 1.0 (2026-12-23)

Primera versión estable. Subida por trozos con reanudación, descarga de la carpeta compartida,
avisos por Telegram y bot de control personal. Incluye todas las correcciones de tres rondas de
auditoría (revisión de código y pentest).

### Seguridad
- Cabeceras de seguridad completas (CSP, `X-Content-Type-Options`, `X-Frame-Options`,
  `Referrer-Policy: same-origin`, `Permissions-Policy`).
- CSRF comprobado por `Origin`/`Referer` en todas las acciones que cambian algo, incluido
  `/logout`; `next` saneado (sin redirecciones fuera del sitio).
- `X-Forwarded-For` solo con `TRUST_PROXY=1` y usando la última IP (la que añade el proxy);
  el límite de intentos de acceso y su bloqueo usan la IP real del cliente.
- Cookie de sesión `HttpOnly`, `SameSite=Lax` y `Secure` según el esquema; sesiones con
  caducidad deslizante y caducidad absoluta de 30 días.
- Contraseña fuera de los logs; tokens sustituidos por `***` en cualquier mensaje.
- `WEB_BASIC_AUTH=0` permite desactivar la autenticación básica HTTP.
- Tope de conexiones simultáneas (`MAX_CONNS=64`) y por IP (`MAX_CONNS_IP=16`, `503` inmediato
  al llenarse); espera de cabeceras de 30 s.
- Al responder sin haber leído el cuerpo de la petición, la conexión se cierra (evita
  contrabando de peticiones en HTTP keep-alive).
- Saneado de nombres: caracteres de control, caracteres Unicode invisibles/bidi (`Cf`) y
  nombres reservados de Windows (`CON`, `NUL`, `COM7`…) que se reescriben como `_CON`…
- `Range` acotado al tamaño real, un solo rango y sintaxis estricta (multirrango o basura se
  sirve entero); 416 con cabeceras completas; `HEAD` responde como `GET` sin cuerpo.
- Sesiones atadas a la huella de las credenciales: si se cambian (o a mano en el fichero),
  las guardadas dejan de valer; las antiguas sin huella se migran sin alargar su caducidad.
- `/logout` exige `Origin`/`Referer` presente; `Transfer-Encoding` inesperado corta la conexión.
- Bot de Telegram solo atiende chats privados con el dueño (ignora grupos, reenviados y
  remitentes ajenos).
- Ficheros de datos (`creds.json`, `sessions.json`, `config.json`, `*.jsonl`) con permisos `0600`.

### Robustez
- Un lock por subida y bloqueo global para reservas de espacio; las reservas sin actividad
  caducan a los 30 minutos y si no hay espacio se responde `507`.
- Reanudación ligada a las credenciales: se puede reanudar desde otro navegador o tras volver
  a entrar, y al cambiar la contraseña las subidas antiguas dejan de reanudarse.
- Índice en memoria para reanudar sin recorrer `meta/` en cada petición (se reconstruye al
  arrancar).
- `init` con refuerzo de espacio y comprobación de disco en `DEST_DIR` (donde caen los ficheros).
- Escrituras atómicas (`os.replace`) con fichero temporal propio por hilo.
- Apagado ordenado: espera a las peticiones en curso, corta los sockets atascados y borra los
  parciales con timeout por lock (si alguno está escribiendo, lo respeta). Se puede configurar
  desde el bot con `/parciales`.
- Errores internos: traceback solo en los logs; por Telegram un aviso breve.
- `/api/init` devuelve `offset` para reanudar; los trozos por `Range` no cuentan como descarga
  completa en las estadísticas.

### Otros
- `GET /healthz` devuelve `ok 1.0`.
- `Dockerfile` con usuario sin privilegios (`appuser`, uid 10001).
- Ejemplo de `docker-compose` con `TRUST_PROXY`, `WEB_BASIC_AUTH` y `MAX_CONNS`.
