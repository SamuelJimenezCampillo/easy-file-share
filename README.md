# Easy file share

Compartir archivos grandes con un amigo sin cuentas ni instalaciones: un contenedor con dos
páginas, **subir** (reanudable, por trozos) y **descargar** (listado de una carpeta compartida).
Se enciende solo cuando hay algo que compartir y avisa por Telegram cuando una subida o una
descarga termina, así sabes cuándo apagarlo.

![Portada](docs/portada.png)

## Qué hace

- **Subir**: arrastrar y soltar, trozos de 8 MB con reanudación exacta si se corta la conexión,
  sin límite de tamaño (salvo la red de seguridad de espacio libre) y sin sobrescribir archivos.
  Las subidas a medias caducan y se borran a las 24 h sin actividad (`PARTIAL_TTL_H`); los `.part`
  huérfanos (sin ficha) se borran siempre, y al parar el contenedor se borran todas las pendientes
  (`WIPE_PARTIALS_ON_STOP=0` para conservarlas; también se cambia desde Telegram con
  `/parciales`, que guarda la preferencia en `data/config.json`).
- **Descargar**: lista los archivos de una carpeta montada en solo lectura, con casillas para
  elegir varios. Soporta reanudación por rangos HTTP (`Accept-Ranges`).
- **Avisos**: mensaje de Telegram al terminar cada subida y cada descarga.
- **Credenciales aleatorias**: al primer arranque se generan usuario y contraseña aleatorios, se
  guardan en `data/creds.json` (600) (contraseña de 16 caracteres, con letras, números y símbolos como . ? ¿ ! * + _ -) y se muestran en el log del contenedor (`docker logs`).
- **Control por Telegram**: bot propio que responde a `/credenciales` (verlas), `/cambiar` (botones:
  nombre de usuario, contraseña, ambos aleatorios, cerrar) y, para ponerlas a mano,
  `/usuario <nombre>` y `/password <contraseña>`. Al cambiarlas se cierran las sesiones abiertas.
- **Login**: página propia (`/login`), sesión por cookie
  HttpOnly + Secure (30 días, sobrevive reinicios) y enlace para salir. La API acepta también
  Basic Auth para scripts.
- **Seguro por defecto**: todo protegido salvo `/healthz` y `/login`, límite de intentos por
  IP, nombres saneados, descargas atrapadas dentro de la carpeta compartida, contenedor `read_only`
  sin capacidades ni socket de Docker, publicado solo en `127.0.0.1`.
- **Sin dependencias**: Python de la biblioteca estándar y HTML/CSS/JS sin librerías.

![Login](docs/login.png)

![Descargar](docs/descargar.png)

## Uso

```bash
cp .env.example .env          # rellena credenciales y rutas
cp docker-compose.example.yml docker-compose.yml
docker compose up -d --build

# encender / apagar a demanda
docker compose up -d
docker compose stop
```

- Dirección: la que apuntes al proxy inverso (`reverse-proxy.example.conf`).
- Lo que se comparte para descargar se deja en la carpeta `SHARE_PATH` (se monta en solo lectura).
- Lo que suben cae en `UPLOAD_PATH`.
- Logs: `data/uploads.jsonl` y `data/downloads.jsonl` (hora, nombre, tamaño, IP).

- Si hay un proxy inverso delante (nginx, caddy...), pon `TRUST_PROXY=1` en el entorno para que
  se use la IP real del cliente (`X-Forwarded-For`) y `X-Forwarded-Proto` decida si la cookie va
  con `Secure`. Sin proxy, déjalo en `0` y solo se cree la IP del socket.
- `WEB_BASIC_AUTH=0` desactiva la autenticación básica HTTP (`Authorization: Basic`), que por
  defecto se acepta para scripts; la web con formulario y cookie sigue igual.
- `MAX_CONNS=64` limita las conexiones atendidas a la vez; si se llena, las nuevas reciben un
  `503` inmediato en vez de abrir más hilos. `MAX_CONNS_IP=16` es el cupo por IP, para que una
  sola no acapare todas (cabeceras lentas incluidas; el socket tiene 30 s de espera).
- Si `DATA_DIR` y `UPLOAD_PATH` están en sistemas de ficheros distintos, el movimiento final
  copia en vez de renombrar; lo normal es que sean la misma carpeta montada.

Al parar el contenedor, el proxy devuelve una página de "servicio desactivado" en vez de un error.
Con `restart: unless-stopped`, un reinicio del servidor no lo vuelve a encender.

## Qué pasa por dentro

| Ruta | Qué hace |
|---|---|
| `GET /login` · `POST /login` · `GET /logout` | Página de acceso, validación y cierre de sesión |
| `GET /` | Portada con las dos opciones |
| `GET /subir` · `GET /descargar` | Páginas de subida y descarga |
| `POST /api/init` | Abre una subida (o devuelve el offset de una ya empezada con la misma huella) |
| `PATCH /api/upload/<id>` + `X-Upload-Offset` | Añade un trozo; al completar, guarda con nombre único |
| `GET /api/files` | Lista de archivos compartidos |
| `GET /api/upload/<id>` | Offset actual de una subida (reanudar tras recargar) |
| `DELETE /api/file?name=<nombre>` | Borra una subida terminada (nunca si está en curso) |
| `GET /api/download?f=<ruta>` | Descarga (200 o 206 por rango; un solo rango, multi se sirve entero) |
| `PATCH /api/upload/<id>` | Ver arriba |
| `GET /healthz` | Salud, sin autenticación |
| `HEAD` en cualquier ruta | Como `GET` pero sin cuerpo |

Las sesiones se guardan en `data/sessions.json` (600) para que un reinicio del contenedor no
cierre la sesión a quien ya entró; caducan tras 30 días completos aunque se sigan usando y van
atadas a la huella de las credenciales: si cambian, las guardadas dejan de valer (además de
borrarse de memoria). Las
credenciales viven en `data/creds.json` (600) en claro a propósito: el bot las muestra con
`/credenciales` y la autenticación básica necesita compararlas, así que ese fichero (y sus
copias) debe tratarse como un secreto.

El bot de control necesita un token propio (`BOT_TOKEN`): Telegram entrega los mensajes a una sola
instancia, así que no puede ser el mismo bot que usa otra aplicación para leer comandos.
Solo atiende en chat personal (`private`) y solo a los `chat_id` de `BOT_CHATS`/`TG_CHAT`:
en grupos o supergrupos no responde, y los mensajes reenviados se ignoran.

Los temporales van dentro de la carpeta de subidas (`.entrada-tmp`) para que el rename final no
cruce sistemas de ficheros.

## Licencia

MIT
