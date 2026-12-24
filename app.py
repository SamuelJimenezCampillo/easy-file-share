#!/usr/bin/env python3
"""Easy file share: buzón para subir ficheros grandes y página para descargar los compartidos."""
import base64
import contextlib
import errno
import hashlib
import hmac
import html
import json
import math
import os
import re
import secrets
import shutil
import signal
import socket
import sys
import traceback
import threading
import unicodedata
import time
import urllib.parse
import urllib.request
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "1.3.1"
PORT = int(os.environ.get("PORT", "8080"))
DEST = os.environ.get("DEST_DIR", "/destino")
DATA = os.environ.get("DATA_DIR", "/data")
SHARE = os.environ.get("SHARE_DIR", "/compartir")
TMP = os.environ.get("TMP_DIR") or os.path.join(DEST, ".entrada-tmp")
META = os.path.join(DATA, "meta")
LOG = os.path.join(DATA, "uploads.jsonl")
DLOG = os.path.join(DATA, "downloads.jsonl")
MIN_FREE = float(os.environ.get("MIN_FREE_GB", "100")) * 1024 ** 3
MAX_FILE = float(os.environ.get("MAX_FILE_GB", "0")) * 1024 ** 3
CHUNK_MAX = int(os.environ.get("CHUNK_MAX_MB", "32")) * 1024 ** 2
PARTIAL_TTL_H = float(os.environ.get("PARTIAL_TTL_H", "24"))
WIPE_ON_STOP = os.environ.get("WIPE_PARTIALS_ON_STOP", "1").strip().lower() not in ("0", "false", "no")
TG_TOKEN = os.environ.get("TG_TOKEN", "")
HERE = os.path.dirname(os.path.abspath(__file__))
PAGES = {
    "/": "home.html",
    "/subir": "upload.html",
    "/descargar": "download.html",
    "/login": "login.html",
}

LOCK = threading.Lock()
LOCKS = {}
AUTH_FAILS = {}
# bytes servidos por fichero desde la última vez que se avisó (para detectar descarga completa)
DL = {}
# caché que nginx está delante: solo entonces se cree X-Forwarded-For / X-Forwarded-Proto
TRUST_PROXY = os.environ.get("TRUST_PROXY", "0").strip().lower() in ("1", "true", "yes")
# ¿se acepta autenticación HTTP Basic (útil para scripts) además de la cookie de sesión?
WEB_BASIC_AUTH = os.environ.get("WEB_BASIC_AUTH", "1").strip().lower() in ("1", "true", "yes")
# Panel de administración web (/admin): opcional, pensado para quien no quiere usar Telegram.
# Apagado por defecto; usuario y contraseña solo son obligatorios si se enciende.
ADMIN_PANEL_ENABLED = os.environ.get("ADMIN_PANEL_ENABLED", "0").strip().lower() in (
    "1", "true", "yes", "on",
)
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "").strip()
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
ADMIN_SESSIONS = {}  # token -> [caducidad, token CSRF]; solo en memoria: reiniciar cierra el panel
ADMIN_AUTH_FAILS = {}
ADMIN_SESSION_TTL = 12 * 3600
SESSION_IO_LOCK = threading.Lock()
FINAL_LOCK = threading.Lock()
LOG_LOCK = threading.Lock()
# bytes prometidos por subidas en curso: uid -> [bytes, ts de la última actividad]
RESERVED = {}
RESERVE_TTL = 1800  # una reserva sin actividad caduca a los 30 min
# índice de reanudación: (sess, fingerprint, size) -> uid, para no recorrer meta/ en cada init
RESUME_IDX = {}
MAX_CONNS = int(os.environ.get("MAX_CONNS", "64"))
CONN_SEM = threading.BoundedSemaphore(MAX_CONNS)
# tope por IP: 64 sockets abiertos por cualquiera no deben tumbar el servicio (slowloris)
MAX_CONNS_IP = int(os.environ.get("MAX_CONNS_IP", "16"))
CONN_IP = {}
RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL", "CLOCK$", "CONIN$", "CONOUT$",
    *{f"COM{i}" for i in range(1, 10)},
    *{f"LPT{i}" for i in range(1, 10)},
}


def is_reserved_name(name):
    """Mismo criterio en toda la app: 'CON', 'con.txt', 'COM7.log', 'NUL .x'..."""
    return name.split(".")[0].strip().upper() in RESERVED_NAMES
STOPPING = threading.Event()
ACTIVE = [0]
ACTIVE_LOCK = threading.Lock()
ERR_NOTIFY = [0.0]
DL_SEM = threading.BoundedSemaphore(16)
SESSION_FILE = os.path.join(DATA, "sessions.json")
SESSIONS = {}
SESSION_TTL = 30 * 86400
CREDS = {"user": "", "password": ""}
CREDS_FILE = os.path.join(DATA, "creds.json")
TG_OFFSET_FILE = os.path.join(DATA, "tg_offset.txt")
TG_API = os.environ.get("TG_API_BASE", "https://api.telegram.org")
PUBLIC_URL = os.environ.get("PUBLIC_URL", "")
USER_RE = re.compile(r"^[A-Za-z0-9._-]{3,32}$")


SESSION_MAX = 30 * 86400  # caducidad absoluta: ni renovando dura más de 30 días


def cred_tag():
    """Huella corta de las credenciales: las sesiones guardadas con otra no valen."""
    raw = "own:" + CREDS["user"] + ":" + CREDS["password"]
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def load_sessions():
    """Carga sessions.json validando entrada a entrada; una corrupta no tira las demás.
    Devuelve True si hizo falta migrar el formato (float o sin huella de credenciales)."""
    migrado = False
    try:
        with open(SESSION_FILE) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return migrado
    if not isinstance(d, dict):
        return migrado
    if "sessions" in d and "cred" in d:
        if d.get("cred") != cred_tag():
            log("sesiones guardadas con otras credenciales: se descartan")
            return migrado
        d = d.get("sessions")
        if not isinstance(d, dict):
            return migrado
    else:
        migrado = True  # formato antiguo (dict suelto, sin huella de credenciales)
    now = time.time()
    malas = 0
    for k, v in d.items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            # el float antiguo era la caducidad absoluta: se respeta tal cual, no se alarga
            v = [v, v]
            migrado = True
        try:
            ok = (
                isinstance(v, (list, tuple))
                and len(v) == 2
                and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in v)
                and v[0] > now
                and v[1] > now
            )
        except Exception:  # noqa: BLE001
            ok = False
        if ok:
            SESSIONS[k] = [float(v[0]), float(v[1])]
        else:
            malas += 1
    if malas:
        log(f"sesiones: {malas} entrada(s) descartada(s) por inválidas")
    return migrado


def _write_json_600(path, obj):
    """Escribe JSON con permisos 0600 desde el primer momento (sin ventana 644)."""
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def save_sessions():
    """La foto se toma dentro de SESSION_IO_LOCK: si no, un guardado viejo puede
    reescribir el de un logout posterior y resucitar la sesión."""
    try:
        with SESSION_IO_LOCK:
            now = time.time()
            with LOCK:
                for k in [k for k, v in SESSIONS.items() if v[0] < now or v[1] < now]:
                    SESSIONS.pop(k, None)
                snap = dict(SESSIONS)
            _write_json_600(SESSION_FILE, {"cred": cred_tag(), "sessions": snap})
    except OSError as e:
        log(f"no se pudo guardar sesiones: {e}")


def notify_error_allowed():
    """Como mucho un aviso de error interno cada 5 minutos (evita avalanchas)."""
    now = time.time()
    with ACTIVE_LOCK:
        if now - ERR_NOTIFY[0] < 300:
            return False
        ERR_NOTIFY[0] = now
        return True


# sockets de clientes abiertos: al apagar se cortan para desbloquear lecturas a medias
CONNS = set()
CONNS_LOCK = threading.Lock()


def shutdown_conns():
    with CONNS_LOCK:
        socks = list(CONNS)
    for s in socks:
        try:
            s.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


def forget_upload(uid):
    """Suelta la reserva y saca la subida del índice de reanudación."""
    with LOCK:
        RESERVED.pop(uid, None)
        idx_drop_locked(uid)


def idx_drop_locked(uid):
    """Quita del índice las entradas que apuntan a uid (llamar con LOCK tomado)."""
    for k in [k for k, v in RESUME_IDX.items() if v == uid]:
        RESUME_IDX.pop(k, None)


def idx_add_locked(sess, fp, size, uid):
    RESUME_IDX[(sess, fp, size)] = uid


def idx_rebuild():
    """Reedifica el índice de reanudación desde meta/ (solo al arrancar)."""
    try:
        names = [f for f in os.listdir(META) if f.endswith(".json")]
    except OSError:
        return
    with LOCK:
        RESUME_IDX.clear()
        for fn in names:
            try:
                with open(os.path.join(META, fn)) as f:
                    m = json.load(f)
                if (
                    not isinstance(m, dict)
                    or not isinstance(m.get("sess"), str)
                    or not isinstance(m.get("fingerprint"), str)
                    or not isinstance(m.get("size"), int)
                    or isinstance(m.get("size"), bool)
                ):
                    continue
                RESUME_IDX[(m["sess"], m["fingerprint"], m["size"])] = fn[:-5]
            except Exception:  # noqa: BLE001
                continue


def fix_data_perms():
    """Ficheros de datos de versiones anteriores pueden venir con permisos de mas: 0600."""
    for name in (
        "uploads.jsonl",
        "downloads.jsonl",
        "sessions.json",
        "creds.json",
        "config.json",
        "secret.key",
    ):
        path = os.path.join(DATA, name)
        try:
            if os.path.isfile(path) and (os.stat(path).st_mode & 0o777) != 0o600:
                os.chmod(path, 0o600)
        except OSError:
            pass


def migrate_legacy_metas():
    """Fichas anteriores a la ronda 2 (sin 'sess') pasan a ser del usuario actual:
    así una subida a medias que sobrevivió a la actualización se puede reanudar."""
    try:
        names = [f for f in os.listdir(META) if f.endswith(".json")]
    except OSError:
        return
    n = 0
    for fn in names:
        path = os.path.join(META, fn)
        try:
            with open(path) as f:
                m = json.load(f)
            if not isinstance(m, dict) or m.get("sess") or not m.get("fingerprint"):
                continue
            m["sess"] = cred_tag()
            _write_json_600(path, m)
            n += 1
        except Exception:  # noqa: BLE001
            continue
    if n:
        log(f"metadatos antiguos adoptados: {n}")


def release_upload(uid):
    forget_upload(uid)


def reserved_bytes():
    """Bytes prometidos ahora mismo; las reservas inactivas caducan (llamar con LOCK)."""
    now = time.time()
    for k in [k for k, v in RESERVED.items() if now - v[1] > RESERVE_TTL]:
        RESERVED.pop(k, None)
    return sum(v[0] for v in RESERVED.values())


def touch_upload(uid):
    """Renueva la reserva de una subida que sigue recibiendo datos."""
    with LOCK:
        ent = RESERVED.get(uid)
        if ent:
            ent[1] = time.time()


def append_jsonl(path, rec, lock):
    """Añade una línea JSONL con permisos 0600 y serializado (no mezcla escrituras)."""
    try:
        with lock:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def scr(msg):
    """Quita tokens de cualquier texto antes de escribirlo en logs."""
    msg = str(msg)
    for tok in (TG_TOKEN, ADMIN_PASSWORD):
        if tok:
            msg = msg.replace(tok, "***")
    return msg


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def human(n):
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.0f} {u}" if u in ("B", "KB") else f"{n:.1f} {u}"
        n /= 1024
    return f"{n} B"


@contextlib.contextmanager
def upload_lock(uid, timeout=None):
    """Lock por subida con recuento de usuarios: no se reutiliza uno viejo en espera.
    Con timeout, devuelve en el `yield` si se consiguió (útil al apagar)."""
    with LOCK:
        ent = LOCKS.setdefault(uid, [threading.Lock(), 0])
        ent[1] += 1
    acquired = ent[0].acquire() if timeout is None else ent[0].acquire(timeout=timeout)
    try:
        yield acquired
    finally:
        if acquired:
            ent[0].release()
        with LOCK:
            ent[1] -= 1
            if ent[1] <= 0 and LOCKS.get(uid) is ent:
                LOCKS.pop(uid, None)


def free_bytes():
    st = os.statvfs(DEST)
    return st.f_bavail * st.f_frsize


def sanitize(name):
    name = (name or "").replace("\\", "/").split("/")[-1]
    name = "".join(
        c for c in name if ord(c) >= 32 and c != "\x7f" and unicodedata.category(c) != "Cf"
    )
    name = re.sub(r'[<>:"|?*]', "_", name).strip().strip(".")
    if is_reserved_name(name):
        name = "_" + name
    if not name:
        name = "archivo"
    if len(name.encode("utf-8", "ignore")) > 200:
        stem, ext = os.path.splitext(name)
        ext = ext[:20]
        b = stem.encode("utf-8", "ignore")[: 200 - len(ext.encode())]
        name = b.decode("utf-8", "ignore").strip() + ext
    return name


def unique_path(name):
    stem, ext = os.path.splitext(name)
    cand = name
    i = 2
    while os.path.exists(os.path.join(DEST, cand)):
        cand = f"{stem} ({i}){ext}"
        i += 1
    return os.path.join(DEST, cand)


def notify(text):
    chat = tg_chat()
    if not TG_TOKEN or not chat:
        return

    def _send():
        try:
            data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
            req = urllib.request.Request(
                f"{TG_API.rstrip('/')}/bot{TG_TOKEN}/sendMessage", data=data
            )
            urllib.request.urlopen(req, timeout=15).read()
        except Exception as e:  # noqa: BLE001
            log(f"telegram error: {scr(e)[:200]}")

    threading.Thread(target=_send, daemon=True).start()


def cleanup_partials():
    """Borra subidas a medias (parcial + ficha) con más de PARTIAL_TTL_H horas sin actividad."""
    cutoff = time.time() - PARTIAL_TTL_H * 3600
    removed = 0
    try:
        names = os.listdir(META)
    except OSError:
        return 0
    for fn in names:
        if not fn.endswith(".json"):
            continue
        uid = fn[:-5]
        mp = os.path.join(META, fn)
        pp = os.path.join(TMP, uid + ".part")
        try:
            with open(mp) as f:
                ts = float(json.load(f).get("ts", 0))
        except Exception:  # noqa: BLE001
            ts = 0
        if not ts:
            try:
                ts = os.path.getmtime(mp)  # ficha corrupta: mejor su fecha que borrarla ya
            except OSError:
                ts = 0
        try:
            ts = max(ts, os.path.getmtime(pp))
        except OSError:
            pass
        if ts and ts < cutoff:
            with upload_lock(uid):
                # otra petición pudo escribir mientras esperábamos el lock
                try:
                    with open(mp) as f:
                        ts = float(json.load(f).get("ts", 0))
                except Exception:  # noqa: BLE001
                    ts = 0
                if not ts:
                    try:
                        ts = os.path.getmtime(mp)
                    except OSError:
                        ts = 0
                try:
                    ts = max(ts, os.path.getmtime(pp))
                except OSError:
                    pass
                if ts >= cutoff:
                    continue
                for f in (pp, mp):
                    try:
                        os.remove(f)
                    except OSError:
                        pass
                forget_upload(uid)
            removed += 1
            log(f"parcial caducado ({PARTIAL_TTL_H:.0f}h) borrado {uid[:8]}")
    if removed:
        log(f"limpieza: {removed} subida(s) parcial(es) caducada(s)")
    return removed


def wipe_partials():
    """Borra subidas a medias (parcial y ficha juntos). Las que tengan un hilo
    escribiendo no se tocan: su ficha se queda para que cleanup_partials las vea."""
    n = 0
    uids = set()
    try:
        for fn in os.listdir(TMP):
            if fn.endswith(".part"):
                uids.add(fn[:-5])
    except OSError:
        pass
    try:
        for fn in os.listdir(META):
            if fn.endswith(".json"):
                uids.add(fn[:-5])
    except OSError:
        pass
    for uid in uids:
        try:
            with upload_lock(uid, timeout=3) as got:
                if not got:
                    # hay un hilo escribiendo ese parcial: no se toca ni el parcial ni su ficha
                    log(f"apagado: no se pudo borrar {uid[:8]} (subida activa)")
                    continue
                for path in (os.path.join(TMP, uid + ".part"), os.path.join(META, uid + ".json")):
                    try:
                        os.remove(path)
                    except FileNotFoundError:
                        pass
                forget_upload(uid)
            n += 1
        except OSError:
            pass
    return n


def cleanup_orphans():
    """Borra .part sin ficha (huérfanos): ya no se pueden reanudar."""
    try:
        parts = [f for f in os.listdir(TMP) if f.endswith(".part")]
    except OSError:
        return 0
    gone = 0
    for fn in parts:
        uid = fn[:-5]
        if not os.path.exists(os.path.join(META, uid + ".json")):
            try:
                os.remove(os.path.join(TMP, fn))
                gone += 1
                release_upload(uid)
                log(f"parcial huérfano borrado {uid[:8]}")
            except OSError:
                pass
    return gone


def _ignored(name):
    """Ficheros/carpetas de metadatos que no son compartibles: ocultos del sistema
    (empiezan por punto), los stream indexados de Synology (`@eaDir`, `@...`) y
    la papelera `#recycle`."""
    return name.startswith((".", "@")) or name.lower() == "#recycle"


def list_shared():
    out = []
    base = os.path.abspath(SHARE)
    for root, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if not _ignored(d))
        for fn in sorted(files):
            if _ignored(fn):
                continue
            p = os.path.join(root, fn)
            if os.path.islink(p) or not os.path.isfile(p):
                continue
            rel = os.path.relpath(p, base).replace(os.sep, "/")
            try:
                st = os.stat(p)
            except OSError:
                continue
            out.append(
                {"path": rel, "name": rel, "size": st.st_size, "mtime": int(st.st_mtime)}
            )
    out.sort(key=lambda x: (-x["mtime"], x["name"].lower()))
    return out


def resolve_shared(rel):
    """Devuelve la ruta real de un fichero de /compartir o None si no es válido."""
    if not rel or rel.startswith("/") or "\x00" in rel:
        return None
    if any(_ignored(part) for part in rel.split("/")):
        return None
    base = os.path.realpath(SHARE)
    p = os.path.realpath(os.path.join(base, rel))
    if not p.startswith(base + os.sep):
        return None
    if os.path.islink(p) or not os.path.isfile(p):
        return None
    return p



# ---------- credenciales y bot de Telegram ----------
def gen_user():
    bases = ["amigo", "invitado", "comparte", "envio", "amistad"]
    return secrets.choice(bases) + "-" + "".join(secrets.choice("0123456789") for _ in range(4))


PASS_ALPHABET = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKMNPQRSTUVWXYZ23456789!@#$%&*?+-_.=~¿¡"
PASS_SPECIAL = "!@#$%&*?+-_.=~¿¡"


def gen_pass():
    chars = [secrets.choice(PASS_ALPHABET) for _ in range(16)]
    if not any(c in PASS_SPECIAL for c in chars):
        chars[secrets.randbelow(len(chars))] = secrets.choice(PASS_SPECIAL)
    return "".join(chars)


def save_creds():
    _write_json_600(CREDS_FILE, CREDS)


def log_creds(label):
    log(f"{label}: usuario={CREDS['user']} contraseña=(oculta)")
    if ADMIN_PANEL_ENABLED:
        log("  (para cambiarlas: panel web /admin o bot de Telegram, /credenciales y /cambiar)")
    else:
        log("  (para cambiarlas: bot de Telegram, comandos /credenciales y /cambiar)")


def load_or_create_creds():
    try:
        with open(CREDS_FILE) as f:
            d = json.load(f)
        if d.get("user") and d.get("password"):
            CREDS.update(user=d["user"], password=d["password"])
            log_creds("credenciales actuales del acceso web")
            return
    except FileNotFoundError:
        pass
    except Exception as e:  # noqa: BLE001
        log(f"creds.json ilegible ({e}); se generan nuevas")
    CREDS.update(user=gen_user(), password=gen_pass())
    save_creds()
    log_creds("credenciales generadas al arrancar")


def change_creds(user=None, password=None):
    if user is not None:
        CREDS["user"] = user
    if password is not None:
        CREDS["password"] = password
    save_creds()
    with LOCK:
        SESSIONS.clear()
        RESUME_IDX.clear()
        RESERVED.clear()
    save_sessions()
    log(f"credenciales cambiadas: usuario={CREDS['user']} contraseña=(oculta) (sesiones cerradas)")


def tg_call(method, params=None, timeout=40):
    url = f"{TG_API}/bot{TG_TOKEN}/{method}"
    data = urllib.parse.urlencode(
        {k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in (params or {}).items()}
    ).encode()
    req = urllib.request.Request(url, data=data)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def tg_send(chat, text, keyboard=None, message_id=None, parse_mode=None):
    params = {"chat_id": chat, "text": text}
    if keyboard:
        params["reply_markup"] = keyboard
    if parse_mode:
        params["parse_mode"] = parse_mode
    method = "sendMessage"
    if message_id:
        method = "editMessageText"
        params["message_id"] = message_id
    try:
        return tg_call(method, params)
    except Exception as e:  # noqa: BLE001
        log(f"tg send error: {scr(e)[:150]}")
        return None


def creds_text():
    txt = (
        f"Nombre de usuario: <code>{html.escape(CREDS['user'])}</code>\n"
        f"Contraseña: <code>{html.escape(CREDS['password'])}</code>"
    )
    if PUBLIC_URL:
        txt += f"\n{PUBLIC_URL}"
    txt += "\n\nToca el nombre de usuario o la contraseña para copiarlos."
    return txt


def bot_keyboard():
    return {
        "inline_keyboard": [
            [{"text": "🎲 Nuevo nombre de usuario", "callback_data": "r:u"}],
            [{"text": "🎲 Nueva contraseña", "callback_data": "r:p"}],
            [{"text": "🎲 Nuevo nombre de usuario y contraseña", "callback_data": "r:b"}],
            [{"text": "✖️ Cerrar", "callback_data": "c:x"}],
        ]
    }


CONFIG_PATH = os.path.join(DATA, "config.json")


def _cfg_load():
    """Devuelve (dict, ok): ok=False si el fichero existe pero no se puede leer o está corrupto."""
    try:
        with open(CONFIG_PATH) as f:
            d = json.load(f)
        return (d if isinstance(d, dict) else {}), True
    except FileNotFoundError:
        return {}, True
    except Exception:  # noqa: BLE001
        return {}, False


_CFG_BAD_LOGGED = [False]


def _cfg_read():
    d, ok = _cfg_load()
    if not ok and not _CFG_BAD_LOGGED[0]:
        _CFG_BAD_LOGGED[0] = True
        log("config.json ilegible o corrupto: no se modifica ni se registra el chat hasta arreglarlo")
    return d


def _cfg_write(k, v):
    with SESSION_IO_LOCK:
        d, ok = _cfg_load()
        if not ok:
            log("config.json ilegible o corrupto: no se guarda el cambio")
            return False
        d[k] = v
        _write_json_600(CONFIG_PATH, d)
        return True


def tg_chat():
    """Chat de Telegram registrado: destino de los avisos y único autorizado para los comandos."""
    v = _cfg_read().get("tg_chat")
    return str(v) if v not in (None, "") else ""


def claim_chat(chat_obj, from_id, who=""):
    """Registra el primer chat privado que escribe /start al bot. Devuelve True si lo ha registrado."""
    chat_obj = chat_obj or {}
    if chat_obj.get("type") != "private":
        return False
    cid = str(chat_obj.get("id", ""))
    if not cid or (from_id is not None and str(from_id) != cid):
        return False
    # Comprobar y escribir con el mismo lock: dos /start a la vez no pueden reclamar ambos.
    with SESSION_IO_LOCK:
        d, ok = _cfg_load()
        if not ok or str(d.get("tg_chat") or "").strip():
            return False
        d["tg_chat"] = cid
        _write_json_600(CONFIG_PATH, d)
    log(f"telegram: chat registrado ({cid}{', ' + who if who else ''}); será el destino de los avisos y el único autorizado")
    return True


def wipe_setting():
    """Valor efectivo: lo guardado por Telegram si existe; si no, la variable de entorno."""
    v = _cfg_read().get("wipe_partials_on_stop")
    return v if isinstance(v, bool) else WIPE_ON_STOP


def partials_text():
    cur = wipe_setting()
    state = "se <b>borran</b>" if cur else "se <b>conservan</b>"
    return (
        "Subidas a medias al parar el contenedor\n\n"
        f"Ahora: {state}.\n\n"
        f"Las subidas a medias caducan solas a las {PARTIAL_TTL_H:.0f} h sin actividad (se borran).\n\n"
        "Toca un botón para cambiarlo (se guarda y sobrevive a reinicios)."
    )


def partials_keyboard():
    return {
        "inline_keyboard": [
            [{"text": "🗑 Borrar al parar", "callback_data": "w:1"},
             {"text": "💾 Conservar al parar", "callback_data": "w:0"}],
            [{"text": "✖️ Cerrar", "callback_data": "c:x"}],
        ]
    }


def bot_error(chat, title, detail):
    tg_send(chat, f"❌ <b>{html.escape(title)}</b>\n{html.escape(detail)}", parse_mode="HTML")


def user_error(arg, usage="Uso: /usuario <nombre>"):
    if not arg:
        return "Falta el nombre de usuario." + (f" {usage}" if usage else "")
    if any(c.isspace() for c in arg):
        return "El nombre de usuario no puede tener espacios."
    if len(arg) < 3:
        return f"El nombre de usuario debe tener al menos 3 caracteres (tiene {len(arg)})."
    if len(arg) > 32:
        return f"El nombre de usuario no puede pasar de 32 caracteres (tiene {len(arg)})."
    bad = sorted({c for c in arg if not re.match(r"[A-Za-z0-9._-]", c)})
    if bad:
        return "El nombre de usuario solo admite letras (sin tildes ni ñ), números y . _ - ; no vale: " + " ".join(bad)
    if arg == CREDS["user"]:
        return "Ese ya es el nombre de usuario actual; no se ha cambiado nada."
    return None


def pass_error(arg, usage="Uso: /password <contraseña>"):
    if not arg:
        return "Falta la contraseña." + (f" {usage}" if usage else "")
    if any(c.isspace() for c in arg):
        return "La contraseña no puede tener espacios."
    if len(arg) < 8:
        return f"La contraseña debe tener al menos 8 caracteres (tiene {len(arg)})."
    if len(arg) > 64:
        return f"La contraseña no puede pasar de 64 caracteres (tiene {len(arg)})."
    if arg == CREDS["password"]:
        return "Esa ya es la contraseña actual; no se ha cambiado nada."
    return None


def bot_help():
    return (
        "Easy file share — control del acceso web\n\n"
        "/credenciales — ver el nombre de usuario y la contraseña\n"
        "/cambiar — abrir el menú para cambiar el nombre de usuario y/o la contraseña\n"
        "/usuario — cambiar el nombre de usuario (te pido el nuevo después; 3-32: letras, números, . _ -)\n"
        "/password — cambiar la contraseña (te pido la nueva después; 8-64, sin espacios)\n"
        "/parciales — qué hacer con las subidas a medias al parar el contenedor (borrarlas o conservarlas)\n\n"
        "Al cambiar las credenciales se cierran las sesiones abiertas.\n"
        "Puedes cerrar el menú de botones con ✖️ Cerrar."
    )


BOT_PENDING = {}  # chat -> (modo, momento): esperando nombre de usuario o contraseña
PENDING_TTL = 600


def ask_keyboard():
    return {"inline_keyboard": [[{"text": "✖️ Cancelar", "callback_data": "in:c"}]]}


def ask_text(mode):
    if mode == "user":
        return "Nuevo nombre de usuario\n\nEscribe el nombre de usuario que quieres (3-32: letras, números y . _ -) y envíamelo como mensaje."
    return "Nueva contraseña\n\nEscribe la contraseña que quieres (8-64, sin espacios) y envíamelo como mensaje."


def ask_pending(chat, mode):
    r = tg_send(chat, ask_text(mode), ask_keyboard())
    mid = (((r or {}).get("result") or {}).get("message_id")) if isinstance(r, dict) else None
    BOT_PENDING[chat] = (mode, time.time(), mid)


def clear_prompt(chat, mid, text):
    if mid:
        tg_send(chat, text, {"inline_keyboard": []}, message_id=mid)


def bot_chat_ok(chat_obj, from_id=None):
    """El bot solo atiende en chat personal (privado) y solo a los chats permitidos."""
    chat_obj = chat_obj or {}
    if chat_obj.get("type") != "private":
        return False
    cid = str(chat_obj.get("id", ""))
    if not cid or cid != tg_chat():
        return False
    if from_id is not None and str(from_id) != cid:
        return False
    return True


def bot_handle_message(msg):
    chat_obj = msg.get("chat", {}) or {}
    chat = str(chat_obj.get("id", ""))
    # nada de mensajes reenviados: solo lo que escribe Samuel en su chat
    if msg.get("forward_origin") or msg.get("forward_from") or msg.get("forward_date"):
        return
    text = (msg.get("text") or "").strip()
    if not text:
        return
    frm = msg.get("from") or {}
    # Solo /start reclama el chat la primera vez: un mensaje suelto o reenviado no lo hace.
    is_start = text.split()[0].split("@")[0].lower() == "/start" if text else False
    first = not tg_chat() and is_start and claim_chat(
        chat_obj, frm.get("id"), str(frm.get("username") or frm.get("first_name") or "")
    )
    if not bot_chat_ok(chat_obj, (msg.get("from") or {}).get("id")):
        if chat_obj.get("type") and chat_obj.get("type") != "private":
            log(f"bot: ignorado mensaje de chat {chat_obj.get('type')} (solo chat personal)")
        return
    if first:
        tg_send(chat, "Chat registrado: aquí llegarán los avisos y solo este chat puede usar los comandos.")
        if not text.startswith("/"):
            return
    if not text.startswith("/"):
        mode, ts, mid = BOT_PENDING.get(chat, (None, 0, None))
        if not mode:
            return
        if time.time() - ts > PENDING_TTL:
            BOT_PENDING.pop(chat, None)
            tg_send(chat, "Pasó demasiado tiempo: no se ha cambiado nada. Repite el comando cuando quieras.")
            return
        if mode == "user":
            err = user_error(text)
            if err:
                bot_error(chat, "No se ha cambiado el nombre de usuario", err)
                ask_pending(chat, "user")
                return
            change_creds(user=text)
            BOT_PENDING.pop(chat, None)
            clear_prompt(chat, mid, "Nombre de usuario cambiado.")
            tg_send(chat, "Nombre de usuario cambiado\n" + creds_text(), parse_mode="HTML")
            return
        err = pass_error(text)
        if err:
            bot_error(chat, "No se ha cambiado la contraseña", err)
            ask_pending(chat, "pass")
            return
        change_creds(password=text)
        BOT_PENDING.pop(chat, None)
        clear_prompt(chat, mid, "Contraseña cambiada.")
        tg_send(chat, "Contraseña cambiada\n" + creds_text(), parse_mode="HTML")
        return
    BOT_PENDING.pop(chat, None)
    cmd, _, arg = text.partition(" ")
    cmd = cmd.split("@")[0].lower()
    arg = arg.strip()
    if cmd in ("/start", "/ayuda", "/help"):
        tg_send(chat, bot_help())
    elif cmd in ("/credenciales", "/ver"):
        tg_send(chat, "Credenciales actuales\n" + creds_text(), parse_mode="HTML")
    elif cmd == "/cambiar":
        tg_send(chat, "Elige qué cambiar:\n\n" + creds_text(), bot_keyboard(), parse_mode="HTML")
    elif cmd == "/usuario":
        if not arg:
            ask_pending(chat, "user")
            return
        err = user_error(arg)
        if err:
            bot_error(chat, "No se ha cambiado el nombre de usuario", err)
            return
        change_creds(user=arg)
        tg_send(chat, "Nombre de usuario cambiado\n" + creds_text(), parse_mode="HTML")
    elif cmd in ("/parciales", "/parcial", "/parciales_al_parar"):
        if arg.lower() in ("borrar", "si", "sí", "on", "1"):
            _cfg_write("wipe_partials_on_stop", True)
            log("ajuste Telegram: al parar se borran las subidas a medias")
            tg_send(chat, partials_text(), partials_keyboard(), parse_mode="HTML")
        elif arg.lower() in ("conservar", "no", "off", "0"):
            _cfg_write("wipe_partials_on_stop", False)
            log("ajuste Telegram: al parar se conservan las subidas a medias")
            tg_send(chat, partials_text(), partials_keyboard(), parse_mode="HTML")
        elif arg:
            bot_error(chat, "Argumento no válido", "Uso: /parciales borrar  o  /parciales conservar")
        else:
            tg_send(chat, partials_text(), partials_keyboard(), parse_mode="HTML")
    elif cmd == "/password":
        if not arg:
            ask_pending(chat, "pass")
            return
        err = pass_error(arg)
        if err:
            bot_error(chat, "No se ha cambiado la contraseña", err)
            return
        change_creds(password=arg)
        tg_send(chat, "Contraseña cambiada\n" + creds_text(), parse_mode="HTML")
    else:
        bot_error(chat, "No conozco ese comando", "Escribe /ayuda para ver los comandos disponibles.")


def bot_handle_callback(cb):
    chat_obj = (cb.get("message") or {}).get("chat", {}) or {}
    chat = str(chat_obj.get("id", ""))
    mid = (cb.get("message") or {}).get("message_id")
    if not bot_chat_ok(chat_obj, (cb.get("from") or {}).get("id")):
        if chat_obj.get("type") and chat_obj.get("type") != "private":
            log(f"bot: ignorado botón de chat {chat_obj.get('type')} (solo chat personal)")
        return
    try:
        tg_call("answerCallbackQuery", {"callback_query_id": cb.get("id", "")})
    except Exception:  # noqa: BLE001
        pass
    data = cb.get("data", "")
    if data == "in:c":
        BOT_PENDING.pop(chat, None)
        tg_send(
            chat,
            "Cancelado. No se ha cambiado nada.",
            {"inline_keyboard": []},
            message_id=mid,
        )
        return
    if data in ("w:1", "w:0"):
        _cfg_write("wipe_partials_on_stop", data == "w:1")
        log(f"ajuste Telegram: al parar {'se borran' if data == 'w:1' else 'se conservan'} las subidas a medias")
        tg_send(chat, partials_text(), partials_keyboard(), message_id=mid, parse_mode="HTML")
        return
    if data == "c:x":
        tg_send(
            chat,
            "Menú cerrado. Escribe /credenciales o /cambiar cuando quieras.",
            {"inline_keyboard": []},
            message_id=mid,
        )
        return
    if data == "r:u":
        change_creds(user=gen_user())
    elif data == "r:p":
        change_creds(password=gen_pass())
    elif data == "r:b":
        change_creds(user=gen_user(), password=gen_pass())
    else:
        return
    tg_send(chat, "Credenciales actualizadas\n" + creds_text(), bot_keyboard(), message_id=mid, parse_mode="HTML")


def bot_handle_update(upd):
    if "message" in upd:
        bot_handle_message(upd["message"])
    elif "callback_query" in upd:
        bot_handle_callback(upd["callback_query"])


def bot_loop():
    offset = 0
    try:
        with open(TG_OFFSET_FILE) as f:
            offset = int(f.read().strip() or 0)
    except Exception:  # noqa: BLE001
        pass
    if offset == 0:
        # Descarta los mensajes anteriores al arranque: un mensaje viejo no debe reclamar el chat.
        try:
            r = tg_call("getUpdates", {"offset": -1, "timeout": 0}, timeout=15)
            res = r.get("result") or [] if isinstance(r, dict) else []
            if res:
                offset = max(int(u["update_id"]) for u in res) + 1
                tmp = TG_OFFSET_FILE + ".tmp"
                with open(tmp, "w") as f:
                    f.write(str(offset))
                os.replace(tmp, TG_OFFSET_FILE)
                log(f"telegram: descartados mensajes anteriores al arranque (offset {offset})")
        except Exception as e:  # noqa: BLE001
            log(f"telegram: no se pudieron descartar mensajes pendientes: {scr(e)[:120]}")
    log("bot de Telegram activo (polling)")
    while True:
        try:
            r = tg_call(
                "getUpdates",
                {"timeout": 25, "offset": offset, "allowed_updates": json.dumps(["message", "callback_query"])},
                timeout=45,
            )
            if not r.get("ok"):
                log(f"getUpdates fallo: {scr(r.get('description'))}")
                if r.get("error_code") == 409:
                    log("409: otro proceso está leyendo este bot (¿TG_TOKEN repetido en otra app?)")
                time.sleep(3)
                continue
            for u in r.get("result", []):
                offset = max(offset, int(u["update_id"]) + 1)
                try:
                    bot_handle_update(u)
                except Exception as e:  # noqa: BLE001
                    log(f"tg comando falló: {scr(e)}")
            try:
                tmp = TG_OFFSET_FILE + ".tmp"
                with open(tmp, "w") as f:
                    f.write(str(offset))
                os.replace(tmp, TG_OFFSET_FILE)
            except OSError:
                pass
        except Exception as e:  # noqa: BLE001
            log(f"tg poll error: {scr(e)[:160]}")
            time.sleep(5)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    @staticmethod
    def _reject(request):
        try:
            request.sendall(
                b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n"
                b"Connection: close\r\n\r\n"
            )
        except OSError:
            pass

    @staticmethod
    def _drop_ip(ip):
        with CONNS_LOCK:
            n = CONN_IP.get(ip, 0) - 1
            if n > 0:
                CONN_IP[ip] = n
            else:
                CONN_IP.pop(ip, None)

    def process_request(self, request, client_address):
        ip = client_address[0] if client_address else "?"
        with CONNS_LOCK:
            if CONN_IP.get(ip, 0) >= MAX_CONNS_IP:
                sobre = True  # esta IP ya tiene su cupo
            else:
                sobre = False
                CONN_IP[ip] = CONN_IP.get(ip, 0) + 1
        if sobre:
            self._reject(request)
            self.shutdown_request(request)
            return
        # tope de conexiones simultáneas: más allá, 503 y a casa (evita miles de hilos)
        if not CONN_SEM.acquire(blocking=False):
            self._drop_ip(ip)
            self._reject(request)
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            CONN_SEM.release()
            self._drop_ip(ip)
            raise

    def process_request_thread(self, request, client_address):
        ip = client_address[0] if client_address else "?"
        try:
            super().process_request_thread(request, client_address)
        finally:
            CONN_SEM.release()
            self._drop_ip(ip)


class Handler(BaseHTTPRequestHandler):
    server_version = "easyfileshare"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 30  # corta clientes que dejan la conexión colgada (cabeceras lentas)

    # ---------- utilidades ----------
    def log_message(self, fmt, *args):
        pass

    def setup(self):
        self._body_read = False
        self._responded = False
        super().setup()
        with CONNS_LOCK:
            CONNS.add(self.connection)

    def finish(self):
        with CONNS_LOCK:
            CONNS.discard(self.connection)
        super().finish()

    def _close_if_body_pending(self):
        """Si respondemos sin haber leído el cuerpo, cerramos: si no, la siguiente
        petición de la conexión se leería dentro de los bytes sobrantes."""
        if getattr(self, "_body_read", False):
            return
        h = getattr(self, "headers", None)
        if h is None:
            return
        try:
            if h.get("Content-Length") not in (None, "0") or h.get("Transfer-Encoding"):
                self.close_connection = True
        except Exception:  # noqa: BLE001
            self.close_connection = True

    def sec_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; "
            "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
            "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
        )

    def send_json(self, code, obj):
        body = json.dumps(obj).encode()
        self._close_if_body_pending()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.sec_headers()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_text(self, code, text, ctype="text/plain; charset=utf-8"):
        body = text.encode()
        self._close_if_body_pending()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.sec_headers()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_page(self, filename):
        with open(os.path.join(HERE, "static", filename), "rb") as f:
            page = f.read()
        self._close_if_body_pending()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.send_header("Cache-Control", "no-store")
        self.sec_headers()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(page)

    def peer_ip(self):
        return self.client_address[0] or "?"

    def client_ip(self):
        """IP real solo si hay un proxy de confianza delante; si no, la del socket."""
        fwd = self.headers.get("X-Forwarded-For", "")
        if TRUST_PROXY and fwd:
            # nginx añade la IP que ve al final; usar la última manda sobre lo que invente el cliente
            return fwd.split(",")[-1].strip() or self.peer_ip()
        return self.peer_ip()

    def is_https(self):
        if TRUST_PROXY:
            return self.headers.get("X-Forwarded-Proto", "").strip().lower() == "https"
        return PUBLIC_URL.startswith("https://")

    def same_origin(self, require_header=False):
        """Freno CSRF: si el navegador manda Origin/Referer, debe ser nuestro host.
        require_header=True (logout) no se fía de la ausencia de cabecera."""
        host = (self.headers.get("Host") or "").strip().lower()
        seen = False
        for h in ("Origin", "Referer"):
            v = self.headers.get(h)
            if not v:
                continue
            seen = True
            if v.strip().lower() == "null":
                return False
            ph = urllib.parse.urlsplit(v)
            if not ph.netloc or ph.netloc.lower() != host:
                return False
        return seen or not require_header

    def owner_key(self):
        """Identidad estable para reanudar: la de las credenciales, no la sesión.
        Permite reanudar desde otro navegador o tras volver a entrar, y al cambiar
        la contraseña las subidas viejas dejan de poder reanudarse."""
        return cred_tag()

    def redirect(self, loc):
        self._close_if_body_pending()
        self.send_response(303)
        self.send_header("Location", loc)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.sec_headers()
        self.end_headers()

    def cookie_token(self, name="efs_session"):
        raw = self.headers.get("Cookie", "")
        if not raw:
            return None
        try:
            jar = SimpleCookie()
            jar.load(raw)
        except Exception:  # noqa: BLE001
            return None
        m = jar.get(name)
        return m.value if m else None

    def cookie_session(self):
        token = self.cookie_token()
        if not token:
            return None
        now = time.time()
        with LOCK:
            ent = SESSIONS.get(token)
            if not ent or ent[0] < now or ent[1] < now:
                SESSIONS.pop(token, None)
                return None
            SESSIONS[token] = [now + SESSION_TTL, ent[1]]
            return token

    def cred_check(self, u, p, expected_user=None, expected_password=None, fails_by_ip=None):
        """Compara en tiempo constante con límite de 10 fallos por IP en 5 minutos.
        Sin argumentos comprueba las credenciales web; el panel admin pasa las suyas
        y su propio registro de fallos, para que un ataque a uno no bloquee el otro."""
        if expected_user is None:
            expected_user = CREDS["user"]
        if expected_password is None:
            expected_password = CREDS["password"]
        if fails_by_ip is None:
            fails_by_ip = AUTH_FAILS
        ip = self.client_ip()
        now = time.time()
        with LOCK:
            if len(fails_by_ip) > 200:
                # purga de verdad: IPs cuyos intentos ya han salido de la ventana
                for k in [k for k, v in fails_by_ip.items() if not any(now - t < 300 for t in v)]:
                    fails_by_ip.pop(k, None)
            fails = [t for t in fails_by_ip.get(ip, []) if now - t < 300]
            if fails:
                fails_by_ip[ip] = fails
            else:
                fails_by_ip.pop(ip, None)
            if len(fails) >= 10:
                return False, True
            ok_u = hmac.compare_digest(u.encode("utf-8"), expected_user.encode("utf-8"))
            ok_p = hmac.compare_digest(p.encode("utf-8"), expected_password.encode("utf-8"))
            ok = ok_u and ok_p
            if not ok:
                fails.append(now)  # cuenta en la misma sección crítica
                fails_by_ip[ip] = fails
        return ok, False

    def authed(self):
        if self.cookie_session():
            return True, False
        h = self.headers.get("Authorization", "")
        if WEB_BASIC_AUTH and h.startswith("Basic "):
            try:
                raw = base64.b64decode(h[6:]).decode("utf-8")
                u, _, p = raw.partition(":")
            except Exception:  # noqa: BLE001
                return False, False
            return self.cred_check(u, p)
        return False, False

    def require_auth(self, page=False):
        if self.headers.get("Transfer-Encoding"):
            # no soportamos cuerpos chunked: mejor cortar que leer como si no hubiera cuerpo
            self.close_connection = True
        ok, limited = self.authed()
        if limited:
            if page:
                self.redirect("/login?e=limit")
            else:
                self.send_json(429, {"ok": False, "error": "demasiados intentos"})
            return False
        if not ok:
            if page:
                nxt = urllib.parse.quote(self.path, safe="")
                self.redirect("/login?next=" + nxt)
            else:
                self._close_if_body_pending()
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="Easy file share"')
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.sec_headers()
                self.end_headers()
            return False
        return True

    def handle_form_login(self):
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = 0
        raw = self.rfile.read(min(max(n, 0), 4096)).decode("utf-8", "ignore")
        self._body_read = 0 <= n <= 4096
        qs = urllib.parse.parse_qs(raw)
        u = (qs.get("user") or [""])[0]
        pw = (qs.get("pass") or [""])[0]
        nxt = (qs.get("next") or ["/"])[0]
        pu = urllib.parse.urlsplit(nxt)
        if (
            not nxt.startswith("/")
            or nxt.startswith("//")
            or "\\" in nxt
            or any(ord(c) < 32 for c in nxt)
            or pu.scheme
            or pu.netloc
        ):
            nxt = "/"
        ok, limited = self.cred_check(u, pw)
        if limited:
            self.redirect("/login?e=limit")
            return
        if not ok:
            log(f"login fallido ip={self.client_ip()}")
            self.redirect("/login?e=bad&next=" + urllib.parse.quote(nxt, safe=""))
            return
        token = secrets.token_urlsafe(32)
        now = time.time()
        with LOCK:
            SESSIONS[token] = [now + SESSION_TTL, now + SESSION_MAX]
        save_sessions()
        self._close_if_body_pending()
        self.send_response(303)
        self.send_header("Location", nxt)
        secure = "; Secure" if self.is_https() else ""
        self.send_header(
            "Set-Cookie",
            f"efs_session={token}; Path=/; Max-Age={SESSION_TTL}; HttpOnly{secure}; SameSite=Lax",
        )
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.sec_headers()
        self.end_headers()
        log(f"login ok ip={self.client_ip()}")

    # ---------- panel de administración (/admin) ----------
    def admin_session(self):
        """Token de sesión admin válido o None. Sesión separada de la web y solo en
        memoria: reiniciar el contenedor cierra el panel."""
        token = self.cookie_token("efs_admin")
        if not token:
            return None
        now = time.time()
        with LOCK:
            ent = ADMIN_SESSIONS.get(token)
            if not ent or ent[0] < now:
                ADMIN_SESSIONS.pop(token, None)
                return None
            return token

    def admin_state(self, token=None):
        """Estado del panel. None si la sesión ya no es válida (logout o caducidad
        entre la comprobación y la lectura): el llamador responde 401, nunca 500."""
        token = token or self.admin_session()
        with LOCK:
            ent = ADMIN_SESSIONS.get(token) if token else None
            csrf = ent[1] if ent else None
        if not csrf:
            return None
        cfg, cfg_ok = _cfg_load()
        return {
            "ok": True,
            "csrf_token": csrf,
            "web_user": CREDS["user"],
            "web_password": CREDS["password"],
            "public_url": PUBLIC_URL,
            "wipe_partials_on_stop": wipe_setting(),
            "partial_ttl_h": PARTIAL_TTL_H,
            "config_ok": cfg_ok,
            "telegram_configured": bool(TG_TOKEN),
            "telegram_chat_registered": bool(cfg.get("tg_chat")) if cfg_ok else False,
        }

    def admin_cookie_header(self, value, max_age):
        secure = "; Secure" if self.is_https() else ""
        return (
            f"efs_admin={value}; Path=/admin; Max-Age={max_age}; "
            f"HttpOnly{secure}; SameSite=Strict"
        )

    def handle_admin_login(self):
        data = self.body_json()
        if not isinstance(data, dict):
            self.send_json(400, {"ok": False, "error": "petición inválida"})
            return
        u = data.get("user") if isinstance(data.get("user"), str) else ""
        pw = data.get("pass") if isinstance(data.get("pass"), str) else ""
        ok, limited = self.cred_check(u, pw, ADMIN_USERNAME, ADMIN_PASSWORD, ADMIN_AUTH_FAILS)
        if limited:
            self.send_json(429, {"ok": False, "error": "demasiados intentos; espera unos minutos"})
            return
        if not ok:
            log(f"login admin fallido ip={self.client_ip()}")
            self.send_json(401, {"ok": False, "error": "usuario o contraseña incorrectos"})
            return
        token = secrets.token_urlsafe(32)
        now = time.time()
        with LOCK:
            for k in [k for k, v in ADMIN_SESSIONS.items() if v[0] < now]:
                ADMIN_SESSIONS.pop(k, None)
            ADMIN_SESSIONS[token] = [now + ADMIN_SESSION_TTL, secrets.token_urlsafe(32)]
        body = json.dumps(self.admin_state(token)).encode()
        self._close_if_body_pending()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Set-Cookie", self.admin_cookie_header(token, ADMIN_SESSION_TTL))
        self.sec_headers()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        log(f"login admin ok ip={self.client_ip()}")

    def require_admin(self, mutation=False):
        """True si hay sesión admin (y, en mutaciones, origen y token CSRF válidos)."""
        if not self.admin_session():
            self.send_json(401, {"ok": False, "error": "sin sesión"})
            return False
        if mutation:
            if not self.same_origin(require_header=True):
                self.close_connection = True
                self.send_json(403, {"ok": False, "error": "origen no permitido"})
                return False
            token = self.cookie_token("efs_admin")
            sent = self.headers.get("X-CSRF-Token", "")
            with LOCK:
                expected = ADMIN_SESSIONS.get(token, [0, ""])[1]
            # en bytes: compare_digest con str lanza TypeError si hay no ASCII
            if not sent or not hmac.compare_digest(
                sent.encode("utf-8", "replace"), expected.encode("utf-8")
            ):
                self.send_json(403, {"ok": False, "error": "token CSRF no válido; recarga el panel"})
                return False
        return True

    def handle_admin_action(self):
        if not self.require_admin(mutation=True):
            return
        data = self.body_json()
        if not isinstance(data, dict):
            self.send_json(400, {"ok": False, "error": "petición inválida"})
            return
        action = data.get("action")
        value = data.get("value") if isinstance(data.get("value"), str) else ""
        # Misma lógica que los comandos de Telegram: validación, persistencia y,
        # al cambiar credenciales, cierre de sesiones web e invalidación de reanudables.
        if action == "set_user":
            err = user_error(value.strip(), usage="")
            if err:
                self.send_json(400, {"ok": False, "error": err})
                return
            change_creds(user=value.strip())
            log("panel admin: nombre de usuario web cambiado")
        elif action == "set_password":
            err = pass_error(value, usage="")
            if err:
                self.send_json(400, {"ok": False, "error": err})
                return
            change_creds(password=value)
            log("panel admin: contraseña web cambiada")
        elif action == "random_user":
            change_creds(user=gen_user())
            log("panel admin: nombre de usuario web generado aleatoriamente")
        elif action == "random_password":
            change_creds(password=gen_pass())
            log("panel admin: contraseña web generada aleatoriamente")
        elif action == "random_both":
            change_creds(user=gen_user(), password=gen_pass())
            log("panel admin: usuario y contraseña web generados aleatoriamente")
        elif action == "set_partials":
            wipe = data.get("wipe")
            if not isinstance(wipe, bool):
                self.send_json(400, {"ok": False, "error": "falta wipe"})
                return
            if not _cfg_write("wipe_partials_on_stop", wipe):
                self.send_json(500, {"ok": False, "error": "no se pudo guardar (config.json ilegible)"})
                return
            log(f"panel admin: al parar {'se borran' if wipe else 'se conservan'} las subidas a medias")
        else:
            self.send_json(400, {"ok": False, "error": "acción no conocida"})
            return
        state = self.admin_state()
        if state is None:
            self.send_json(401, {"ok": False, "error": "sin sesión"})
            return
        self.send_json(200, state)

    def body_json(self):
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None
        if n <= 0 or n > 65536:
            if n > 65536:
                self.close_connection = True
            return None
        try:
            out = json.loads(self.rfile.read(n))
            self._body_read = True
            return out
        except Exception:  # noqa: BLE001
            self.close_connection = True
            return None

    # ---------- GET ----------
    def do_HEAD(self):
        """Misma ruta que GET, sin cuerpo (los navegadores y curl -I lo usan)."""
        self.do_GET()

    def do_GET(self):
        if STOPPING.is_set():
            self.close_connection = True
            self.send_json(503, {"ok": False, "error": "servidor deteniéndose"})
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path == "/healthz":
            self.send_text(200, "ok " + VERSION)
            return
        if path == "/admin" or path.startswith("/admin/"):
            if not ADMIN_PANEL_ENABLED:
                self.send_json(404, {"ok": False, "error": "no existe"})
                return
            if path == "/admin":
                self.send_page("admin.html")
                return
            if path == "/admin/api/state":
                if self.require_admin():
                    state = self.admin_state()
                    if state is None:
                        self.send_json(401, {"ok": False, "error": "sin sesión"})
                    else:
                        self.send_json(200, state)
                return
            self.send_json(404, {"ok": False, "error": "no existe"})
            return
        if path == "/login":
            if self.cookie_session():
                self.redirect("/")
                return
            self.send_page("login.html")
            return
        if path == "/logout":
            if not self.same_origin(require_header=True):
                self.send_text(403, "origen no permitido")
                return
            token = self.cookie_token()
            if token:
                with LOCK:
                    SESSIONS.pop(token, None)
                save_sessions()
            self.send_response(303)
            self.send_header("Location", "/login")
            secure = "; Secure" if self.is_https() else ""
            self.send_header(
                "Set-Cookie",
                f"efs_session=; Path=/; Max-Age=0; HttpOnly{secure}; SameSite=Lax",
            )
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        is_page = path in PAGES or path == "/api/download"
        if not self.require_auth(page=is_page):
            return
        if path in PAGES:
            self.send_page(PAGES[path])
            return
        if path == "/api/me":
            self.send_json(
                200,
                {
                    "ok": True,
                    "max_chunk": CHUNK_MAX,
                    "max_file": int(MAX_FILE),
                    "min_free": int(MIN_FREE),
                },
            )
            return
        if path == "/api/files":
            try:
                self.send_json(200, {"ok": True, "files": list_shared()})
            except Exception as e:  # noqa: BLE001
                self.send_json(500, {"ok": False, "error": f"no se pudo listar: {e}"})
            return
        if path == "/api/download":
            if not DL_SEM.acquire(blocking=False):
                self.send_json(
                    503, {"ok": False, "error": "demasiadas descargas a la vez, prueba en un momento"}
                )
                return
            try:
                self.serve_download(parsed.query)
            finally:
                DL_SEM.release()
            return
        self.send_json(404, {"ok": False, "error": "no existe"})

    def serve_download(self, query):
        qs = urllib.parse.parse_qs(query)
        rel = (qs.get("f") or [""])[0]
        p = resolve_shared(rel)
        if not p:
            self.send_json(404, {"ok": False, "error": "fichero no encontrado"})
            return
        size = os.path.getsize(p)
        start, end = 0, size - 1
        partial = False
        rng = self.headers.get("Range")
        # solo un rango "bytes=a-b" bien formado; multirrango o sintaxis rara -> 200 completo
        rvalid = False
        if rng and rng.startswith("bytes=") and size > 0:
            spec = rng[6:].strip()
            a, sep, b = spec.partition("-")
            if sep and "," not in spec and (a or b):
                try:
                    if a == "":
                        n = int(b)
                        if n > 0:
                            start = max(0, size - n)
                            end = size - 1
                            rvalid = True
                    else:
                        start = int(a)
                        end = int(b) if b else size - 1
                        if start >= 0 and (b == "" or end >= start):
                            rvalid = True
                except ValueError:
                    rvalid = False
        if rvalid:
            end = min(end, size - 1)
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.sec_headers()
                self.end_headers()
                return
            partial = True
        length = 0 if size == 0 else end - start + 1
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        disp = urllib.parse.quote(os.path.basename(rel))
        self.send_header(
            "Content-Disposition",
            f'attachment; filename="{disp}"; filename*=UTF-8\'\'{disp}',
        )
        self.send_header("Cache-Control", "no-store")
        self.sec_headers()
        self.end_headers()
        if self.command == "HEAD":
            return
        sent = 0
        ip = self.client_ip()
        try:
            with open(p, "rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    buf = f.read(min(512 * 1024, remaining))
                    if not buf:
                        break
                    self.wfile.write(buf)
                    remaining -= len(buf)
                    sent += len(buf)
        except (BrokenPipeError, ConnectionResetError, OSError):
            log(f"descarga cortada {rel} ({human(sent)}/{human(length)}) ip={ip}")
            return
        self.track_download(rel, size, sent, ip, partial)

    def track_download(self, rel, size, sent, ip, partial):
        # solo cuenta la descarga completa de una vez: los trozos por Range
        # (vídeo, reanudaciones) no deben sumarse como si fuera una descarga entera
        if partial:
            return
        now = time.time()
        notify_now = False
        with LOCK:
            cur = DL.get(rel)
            if not cur or now - cur["ts"] > 6 * 3600 or cur.get("notified"):
                cur = {"bytes": 0, "ts": now}
            if not partial:
                cur["bytes"] = sent
            else:
                cur["bytes"] += sent
            cur["ts"] = now
            if cur["bytes"] >= size and size > 0 and not cur.get("notified"):
                notify_now = True
                DL.pop(rel, None)
            else:
                DL[rel] = cur
        if not notify_now:
            return
        rec = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "name": rel,
            "size": size,
            "ip": ip,
        }
        log(f"descarga completa {rel} ({human(size)}) ip={ip}")
        try:
            append_jsonl(DLOG, rec, LOG_LOCK)
        except OSError:
            pass
        notify(
            "\U0001f4e5 Descarga completada en Easy file share\n"
            f"{rel}\n{human(size)}"
        )

    # ---------- POST ----------
    def send_response(self, code, message=None):
        self._responded = True
        self._close_if_body_pending()  # toda respuesta pasa por aquí: nunca deja cuerpo a medias
        super().send_response(code, message)

    def handle_one_request(self):
        with ACTIVE_LOCK:
            ACTIVE[0] += 1
        try:
            super().handle_one_request()
        except (ConnectionError, BrokenPipeError, TimeoutError) as e:
            # cliente que cierra a medias o deja de leer: no es un error del servidor
            self.close_connection = True
            if not STOPPING.is_set():
                log(f"conexión cortada: {type(e).__name__}: {e}")
        except Exception:  # noqa: BLE001
            tb = traceback.format_exc()
            log("ERROR no controlado:\n" + tb)
            self.close_connection = True
            if not STOPPING.is_set():
                if notify_error_allowed():
                    # el traceback se queda en el log; a Telegram solo un aviso sin datos internos
                    notify(
                        "\U0001f41e Error interno en Easy file share; hay un traceback en los logs"
                    )
                if not self._responded:
                    try:
                        self.send_json(500, {"ok": False, "error": "error interno"})
                    except Exception:  # noqa: BLE001
                        pass
        finally:
            with ACTIVE_LOCK:
                ACTIVE[0] -= 1

    def do_POST(self):
        if STOPPING.is_set():
            self.close_connection = True
            self.send_json(503, {"ok": False, "error": "servidor deteniéndose"})
            return
        if not self.same_origin():
            self.close_connection = True
            self.send_json(403, {"ok": False, "error": "origen no permitido"})
            return
        path = urllib.parse.urlparse(self.path).path
        if path == "/login":
            self.handle_form_login()
            return
        if path == "/admin" or path.startswith("/admin/"):
            if not ADMIN_PANEL_ENABLED:
                self.send_json(404, {"ok": False, "error": "no existe"})
                return
            if path == "/admin/api/login":
                self.handle_admin_login()
                return
            if path == "/admin/api/logout":
                if not self.require_admin(mutation=True):
                    return
                self.body_json()
                with LOCK:
                    ADMIN_SESSIONS.pop(self.cookie_token("efs_admin"), None)
                body = json.dumps({"ok": True}).encode()
                self._close_if_body_pending()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Set-Cookie", self.admin_cookie_header("", 0))
                self.sec_headers()
                self.end_headers()
                self.wfile.write(body)
                log(f"logout admin ip={self.client_ip()}")
                return
            if path == "/admin/api/action":
                self.handle_admin_action()
                return
            self.send_json(404, {"ok": False, "error": "no existe"})
            return
        if not self.require_auth():
            return
        if path != "/api/init":
            self.send_json(404, {"ok": False, "error": "no existe"})
            return
        data = self.body_json()
        if not isinstance(data, dict):
            self.send_json(400, {"ok": False, "error": "petición inválida"})
            return
        raw_size = data.get("size", -1)
        if (
            isinstance(raw_size, bool)
            or not isinstance(raw_size, (int, float))
            or not math.isfinite(raw_size)
        ):
            size = -1
        else:
            size = int(raw_size)
        raw_name = data.get("name")
        name = raw_name[:300] if isinstance(raw_name, str) else ""
        raw_fp = data.get("fingerprint")
        fp = raw_fp[:400] if isinstance(raw_fp, str) else ""
        if size < 0 or not name or not fp:
            self.send_json(400, {"ok": False, "error": "faltan datos"})
            return
        if MAX_FILE and size > MAX_FILE:
            self.send_json(413, {"ok": False, "error": "el archivo supera el máximo"})
            return
        libre = free_bytes()
        if libre - size < MIN_FREE:
            self.send_json(
                507,
                {
                    "ok": False,
                    "error": f"no hay espacio suficiente en el NAS (libre: {human(libre)})",
                },
            )
            return
        cleanup_orphans()
        cleanup_partials()
        sess = self.owner_key()
        key = (sess, fp, size)
        # reserva y alta en el índice en la misma sección crítica; la E/S va fuera
        uid = None
        sin_sitio = False
        en_prep = False
        for _ in range(3):
            with LOCK:
                uid0 = RESUME_IDX.get(key)
                if uid0 is None:
                    # se descuenta también lo prometido por las otras subidas en curso
                    # (las reservas inactivas caducan: ver reserved_bytes)
                    if libre - size - reserved_bytes() < MIN_FREE:
                        sin_sitio = True
                    else:
                        uid = secrets.token_hex(12)
                        RESERVED[uid] = [size, time.time()]
                        idx_add_locked(sess, fp, size, uid)
            if sin_sitio:
                break
            if uid:
                break
            mp = os.path.join(META, uid0 + ".json")
            part = os.path.join(TMP, uid0 + ".part")
            if os.path.exists(mp) and os.path.exists(part):
                try:
                    off = os.path.getsize(part)
                except OSError:
                    off = None
                if off is not None and off <= size:
                    try:
                        with open(mp) as f:
                            m = json.load(f)
                    except Exception:  # noqa: BLE001
                        m = {}
                    if not isinstance(m, dict):
                        m = {}
                    self.send_json(
                        200, {"ok": True, "id": uid0, "offset": off, "name": m.get("name")}
                    )
                    return
            with LOCK:
                if RESUME_IDX.get(key) == uid0:
                    if uid0 in RESERVED:
                        en_prep = True  # otro hilo lo está preparando ahora mismo
                    else:
                        idx_drop_locked(uid0)  # entrada muerta: sin ficha o sin parcial
            if en_prep:
                break
        if sin_sitio:
            self.send_json(
                507, {"ok": False, "error": "no hay espacio suficiente en el NAS ahora mismo"}
            )
            return
        if en_prep:
            self.send_json(409, {"ok": False, "error": "subida en preparación; reintenta"})
            return
        if not uid:
            self.send_json(409, {"ok": False, "error": "reintenta"})
            return
        mpath = os.path.join(META, uid + ".json")
        ppath = os.path.join(TMP, uid + ".part")
        try:
            os.makedirs(TMP, exist_ok=True)
            os.makedirs(META, exist_ok=True)
            _write_json_600(
                mpath,
                {
                    "name": sanitize(name),
                    "size": size,
                    "fingerprint": fp,
                    "sess": sess,
                    "ip": self.client_ip(),
                    "ts": int(time.time()),
                },
            )
            open(ppath, "wb").close()
        except OSError as e:
            # rollback: sin reserva, sin índice y sin restos
            forget_upload(uid)
            for path in (mpath, ppath):
                try:
                    os.remove(path)
                except OSError:
                    pass
            log(f"init fallido {uid[:8]}: {e}")
            self.send_json(500, {"ok": False, "error": "no se pudo preparar la subida"})
            return
        log(f"init {uid[:8]} name={sanitize(name)!r} size={size} ip={self.client_ip()}")
        self.send_json(200, {"ok": True, "id": uid, "offset": 0, "name": sanitize(name)})

    # ---------- DELETE ----------
    def do_DELETE(self):
        if STOPPING.is_set():
            self.close_connection = True
            self.send_json(503, {"ok": False, "error": "servidor deteniéndose"})
            return
        if not self.same_origin():
            self.close_connection = True
            self.send_json(403, {"ok": False, "error": "origen no permitido"})
            return
        if not self.require_auth():
            return
        u = urllib.parse.urlparse(self.path)
        path = u.path
        qs = urllib.parse.parse_qs(u.query)
        m = re.fullmatch(r"/api/upload/([0-9a-f]{24})", path)
        if m:
            uid = m.group(1)
            meta_path = os.path.join(META, uid + ".json")
            if not os.path.exists(meta_path):
                self.send_json(404, {"ok": False, "error": "subida inexistente"})
                return
            with upload_lock(uid):
                for f in (os.path.join(TMP, uid + ".part"), meta_path):
                    try:
                        os.remove(f)
                    except FileNotFoundError:
                        pass
                forget_upload(uid)
            log(f"subida cancelada {uid[:8]}")
            self.send_json(200, {"ok": True})
            return
        if path == "/api/file":
            name = (qs.get("name") or [""])[0]
            if (
                not name
                or len(name) > 200
                or name != os.path.basename(name)
                or "/" in name
                or "\\" in name
                or name.startswith(".")
                or any(ord(c) < 32 or ord(c) == 127 for c in name)
                or is_reserved_name(name)
            ):
                self.send_json(400, {"ok": False, "error": "nombre de archivo inválido"})
                return
            fp = os.path.join(DEST, name)
            if not os.path.isfile(fp):
                self.send_json(404, {"ok": False, "error": "ese archivo no existe en el NAS"})
                return
            try:
                size = os.path.getsize(fp)
                os.remove(fp)
            except OSError as e:
                log(f"no se pudo borrar {name}: {e}")
                self.send_json(500, {"ok": False, "error": "no se pudo borrar el archivo"})
                return
            log(f"archivo borrado {name}")
            notify(
                "\U0001f5d1\ufe0f Subida borrada en Easy file share\n"
                f"{name}\n{human(size)}"
            )
            self.send_json(200, {"ok": True})
            return
        self.send_json(404, {"ok": False, "error": "no existe"})

    # ---------- PATCH ----------
    def do_PATCH(self):
        if STOPPING.is_set():
            self.close_connection = True
            self.send_json(503, {"ok": False, "error": "servidor deteniéndose"})
            return
        if not self.same_origin():
            self.close_connection = True
            self.send_json(403, {"ok": False, "error": "origen no permitido"})
            return
        if not self.require_auth():
            return
        path = urllib.parse.urlparse(self.path).path
        m = re.fullmatch(r"/api/upload/([0-9a-f]{24})", path)
        if not m:
            self.send_json(404, {"ok": False, "error": "no existe"})
            return
        uid = m.group(1)
        try:
            offset = int(self.headers.get("X-Upload-Offset", "-1"))
            length = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            self.send_json(400, {"ok": False, "error": "cabeceras inválidas"})
            return
        if offset < 0 or length < 0:
            self.send_json(400, {"ok": False, "error": "cabeceras inválidas"})
            return
        if length > CHUNK_MAX:
            self.send_json(413, {"ok": False, "error": "trozo demasiado grande"})
            return
        meta_path = os.path.join(META, uid + ".json")
        if not os.path.exists(meta_path):
            self.send_json(404, {"ok": False, "error": "subida caducada o inexistente"})
            return
        with upload_lock(uid):
            if not os.path.exists(meta_path):
                self.send_json(404, {"ok": False, "error": "subida caducada o inexistente"})
                return
            with open(meta_path) as f:
                meta = json.load(f)
            part = os.path.join(TMP, uid + ".part")
            if not os.path.exists(part):
                self.send_json(404, {"ok": False, "error": "subida inexistente"})
                return
            cur = os.path.getsize(part)
            if offset != cur:
                self.send_json(
                    409, {"ok": False, "error": "offset incorrecto", "offset": cur}
                )
                return
            if cur >= meta["size"]:
                # ya tiene todos los bytes (p. ej. no llegó a finalizar): no espera cuerpo
                if length:
                    self.close_connection = True
                    self.send_json(400, {"ok": False, "error": "datos de más"})
                    return
                new = cur
            else:
                if length == 0:
                    self.send_json(200, {"ok": True, "id": uid, "offset": cur, "done": False})
                    return
                if cur + length > meta["size"]:
                    self.close_connection = True
                    self.send_json(400, {"ok": False, "error": "datos de más"})
                    return
                # en streaming a disco (64 KB) para no cargar el trozo entero en memoria
                left = length
                written = 0
                try:
                    with open(part, "ab") as f:
                        while left > 0:
                            buf = self.rfile.read(min(65536, left))
                            if not buf:
                                break
                            f.write(buf)
                            written += len(buf)
                            left -= len(buf)
                except OSError:
                    log(f"error escribiendo trozo {uid[:8]}")
                    self.close_connection = True
                    return
                if written != length:
                    log(f"trozo incompleto {uid[:8]} ({written}/{length})")
                    self.close_connection = True
                    self.send_json(400, {"ok": False, "error": "trozo incompleto"})
                    return
                self._body_read = True
                touch_upload(uid)
                new = cur + written
                if new < meta["size"]:
                    self.send_json(
                        200,
                        {
                            "ok": True,
                            "id": uid,
                            "offset": new,
                            "done": False,
                            "size": meta["size"],
                        },
                    )
                    return
            # ---- completar ----
            final_name = sanitize(meta.get("name"))
            try:
                with FINAL_LOCK:
                    dest = unique_path(final_name)
                    try:
                        os.replace(part, dest)
                    except OSError as ex:
                        if ex.errno != errno.EXDEV:
                            raise
                        # /data y /destino son montajes distintos aunque compartan disco
                        shutil.move(part, dest)
            except OSError as e:
                log(f"finalize error {uid[:8]}: {e}")
                notify(f"\u26a0\ufe0f Error guardando una subida en Easy file share\n{final_name}\n{e}")
                self.send_json(500, {"ok": False, "error": "no se pudo guardar el archivo"})
                return
            try:
                os.remove(meta_path)
            except OSError:
                pass
            forget_upload(uid)
            rec = {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "name": os.path.basename(dest),
                "size": new,
                "id": uid,
                "ip": meta.get("ip", self.client_ip()),
            }
            try:
                append_jsonl(LOG, rec, LOG_LOCK)
            except OSError:
                pass
            log(f"completo {uid[:8]} -> {os.path.basename(dest)} ({human(new)})")
            notify(
                "\U0001f4e5 Subida completada en Easy file share\n"
                f"{os.path.basename(dest)}\n{human(new)}"
            )
            self.send_json(
                200,
                {
                    "ok": True,
                    "id": uid,
                    "offset": new,
                    "done": True,
                    "size": new,
                    "filename": os.path.basename(dest),
                },
            )

def main():
    if ADMIN_PANEL_ENABLED and (not ADMIN_USERNAME or not ADMIN_PASSWORD.strip()):
        # Panel encendido sin credenciales: mejor no arrancar que exponer /admin
        # con un acceso inventado o vacío. No se imprime ningún valor.
        log(
            "ERROR: ADMIN_PANEL_ENABLED=1 pero faltan ADMIN_USERNAME y/o "
            "ADMIN_PASSWORD en el docker compose; no se arranca. "
            "Rellénalos o pon ADMIN_PANEL_ENABLED=0."
        )
        sys.exit(2)
    for d in (DATA, TMP, META, DEST):
        os.makedirs(d, exist_ok=True)
    load_or_create_creds()
    if load_sessions():
        save_sessions()  # persiste la migración al formato con huella de credenciales
    if WEB_BASIC_AUTH:
        log(
            "aviso: se acepta autenticacion HTTP Basic; "
            "WEB_BASIC_AUTH=0 la desactiva"
        )
    log(
        f"escuchando en :{PORT} subidas={DEST} compartir={SHARE} "
        f"libre={human(free_bytes())} min_free={human(MIN_FREE)}"
    )
    if ADMIN_PANEL_ENABLED:
        log("panel de administración web activo en /admin (login propio)")
    if TG_TOKEN:
        # Migración desde 1.0: si venía TG_CHAT en el entorno y no hay chat guardado, se conserva.
        legacy_chat = os.environ.get("TG_CHAT", "").strip().split(",")[0].strip()
        if legacy_chat and not tg_chat():
            if _cfg_write("tg_chat", legacy_chat):
                log("telegram: chat migrado desde la antigua variable TG_CHAT")
        threading.Thread(target=bot_loop, daemon=True).start()
        if not tg_chat():
            log("bot de Telegram activo: escribe /start al bot en privado para registrar el chat")
    fix_data_perms()
    migrate_legacy_metas()
    cleanup_orphans()
    cleanup_partials()
    idx_rebuild()
    log(f"al parar el contenedor: {'borrar' if wipe_setting() else 'conservar'} subidas a medias")

    def _stop(signum, _frame):
        if STOPPING.is_set():
            return
        log(f"parando el contenedor (señal {signum})")
        STOPPING.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    srv = Server(("0.0.0.0", PORT), Handler)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True).start()
    STOPPING.wait()
    # cierra el listener ya: no se aceptan conexiones nuevas mientras se espera a las en curso
    try:
        srv.shutdown()
        srv.server_close()
    except Exception:  # noqa: BLE001
        pass
    # deja terminar lo que esté en curso (hasta 8 s) antes de tocar los parciales
    limite = time.time() + 8
    while time.time() < limite:
        with ACTIVE_LOCK:
            if ACTIVE[0] == 0:
                break
        time.sleep(0.2)
    with ACTIVE_LOCK:
        pendientes = ACTIVE[0]
    if pendientes:
        log(f"quedan {pendientes} petición(es) en curso: se cortan")
        # corta los sockets para desbloquear lecturas atascadas y espera a que suelten locks
        shutdown_conns()
        limite = time.time() + 3
        while time.time() < limite:
            with ACTIVE_LOCK:
                if ACTIVE[0] == 0:
                    break
            time.sleep(0.1)
    else:
        log("sin peticiones en curso")
    if wipe_setting():
        n = wipe_partials()
        log(f"borradas {n} subida(s) parcial(es) al parar")
    os._exit(0)


if __name__ == "__main__":
    main()
