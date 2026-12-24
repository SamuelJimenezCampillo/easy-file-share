#!/usr/bin/env python3
"""Pruebas del panel de administración web (/admin) sin dependencias.

Levanta app.py como subproceso con carpetas temporales y credenciales
desechables. Ejecutar desde la raíz del repo:

    python3 -m unittest discover -s tests -v
"""
import http.cookiejar
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class App:
    def __init__(self, extra_env):
        self.tmp = tempfile.TemporaryDirectory()
        base = self.tmp.name
        self.port = free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        env = dict(os.environ)
        env.update({
            "PORT": str(self.port),
            "DEST_DIR": os.path.join(base, "destino"),
            "DATA_DIR": os.path.join(base, "data"),
            "SHARE_DIR": os.path.join(base, "compartir"),
            "MIN_FREE_GB": "0",
            "TG_TOKEN": "",
        })
        env.update(extra_env)
        self.data_dir = env["DATA_DIR"]
        self.proc = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "app.py")],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )

    def wait_ready(self, timeout=10):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise AssertionError("app.py salió antes de escuchar:\n" + self.output())
            try:
                with urllib.request.urlopen(self.base_url + "/healthz", timeout=2) as r:
                    if r.status == 200:
                        return
            except OSError:
                time.sleep(0.1)
        raise AssertionError("app.py no respondió a /healthz:\n" + self.output())

    def output(self):
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                out, _ = self.proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                out, _ = self.proc.communicate(timeout=5)
            return out
        out, _ = self.proc.communicate(timeout=5)
        return out

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        if self.proc.stdout:
            self.proc.stdout.close()
        self.tmp.cleanup()


class Client:
    """Cliente HTTP mínimo con cookies, como el navegador del panel."""

    def __init__(self, base_url):
        self.base_url = base_url
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar),
            _NoRedirect(),
        )

    def request(self, method, path, body=None, headers=None, origin=True):
        data = None
        hdrs = {}
        if body is not None:
            data = json.dumps(body).encode()
            hdrs["Content-Type"] = "application/json"
        if origin:
            hdrs["Origin"] = self.base_url
        hdrs.update(headers or {})
        req = urllib.request.Request(self.base_url + path, data=data, headers=hdrs, method=method)
        try:
            with self.opener.open(req, timeout=5) as r:
                return r.status, r.headers, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read().decode()

    def json(self, method, path, body=None, headers=None, origin=True):
        status, hdrs, text = self.request(method, path, body, headers, origin)
        return status, hdrs, json.loads(text) if text else {}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class AdminPanelTest(unittest.TestCase):
    def start(self, extra_env):
        app = App(extra_env)
        self.addCleanup(app.stop)
        app.wait_ready()
        return app

    def test_panel_desactivado_no_existe_ni_exige_credenciales(self):
        app = self.start({"ADMIN_PANEL_ENABLED": "0"})
        c = Client(app.base_url)
        for method, path, body in [
            ("GET", "/admin", None),
            ("GET", "/admin/api/state", None),
            ("POST", "/admin/api/login", {"user": "x", "pass": "y"}),
            ("POST", "/admin/api/action", {"action": "random_both"}),
        ]:
            status, _, _ = c.request(method, path, body)
            self.assertEqual(status, 404, f"{method} {path}")

    def test_panel_activado_sin_credenciales_no_arranca(self):
        for extra in [
            {"ADMIN_PANEL_ENABLED": "1"},
            {"ADMIN_PANEL_ENABLED": "1", "ADMIN_USERNAME": "admin"},
            {"ADMIN_PANEL_ENABLED": "1", "ADMIN_PASSWORD": "secreto-desechable"},
        ]:
            app = App(extra)
            self.addCleanup(app.stop)
            out = app.output()
            self.assertEqual(app.proc.returncode, 2, out)
            self.assertIn("ADMIN_USERNAME", out)
            self.assertNotIn("secreto-desechable", out)

    def test_login_acciones_csrf_y_logout(self):
        app = self.start({
            "ADMIN_PANEL_ENABLED": "1",
            "ADMIN_USERNAME": "admin-prueba",
            "ADMIN_PASSWORD": "clave-admin-desechable",
        })
        c = Client(app.base_url)

        status, _, page = c.request("GET", "/admin")
        self.assertEqual(status, 200)
        self.assertIn("Administración", page)

        # Sin sesión no hay estado ni acciones.
        self.assertEqual(c.json("GET", "/admin/api/state")[0], 401)
        self.assertEqual(c.json("POST", "/admin/api/action", {"action": "random_both"})[0], 401)

        # Login incorrecto y correcto.
        status, _, data = c.json("POST", "/admin/api/login",
                                 {"user": "admin-prueba", "pass": "mal"})
        self.assertEqual(status, 401)
        self.assertFalse(data["ok"])
        status, hdrs, state = c.json("POST", "/admin/api/login",
                                     {"user": "admin-prueba", "pass": "clave-admin-desechable"})
        self.assertEqual(status, 200, state)
        cookie = hdrs.get("Set-Cookie", "")
        self.assertIn("efs_admin=", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertIn("Path=/admin", cookie)
        csrf = state["csrf_token"]
        web_user_0, web_pass_0 = state["web_user"], state["web_password"]
        self.assertTrue(web_user_0 and web_pass_0)
        self.assertTrue(state["wipe_partials_on_stop"])

        # CSRF: sin token, con token malo y sin Origin/Referer no se muta nada.
        self.assertEqual(c.json("POST", "/admin/api/action",
                                {"action": "set_partials", "wipe": False})[0], 403)
        self.assertEqual(c.json("POST", "/admin/api/action",
                                {"action": "set_partials", "wipe": False},
                                headers={"X-CSRF-Token": "malo"})[0], 403)
        self.assertEqual(c.json("POST", "/admin/api/action",
                                {"action": "set_partials", "wipe": False},
                                headers={"X-CSRF-Token": csrf}, origin=False)[0], 403)
        status, _, state = c.json("GET", "/admin/api/state")
        self.assertTrue(state["wipe_partials_on_stop"])

        def act(payload):
            return c.json("POST", "/admin/api/action", payload,
                          headers={"X-CSRF-Token": csrf})

        # Parciales: persiste igual que /parciales en data/config.json.
        status, _, state = act({"action": "set_partials", "wipe": False})
        self.assertEqual(status, 200, state)
        self.assertFalse(state["wipe_partials_on_stop"])
        with open(os.path.join(app.data_dir, "config.json")) as f:
            self.assertIs(json.load(f)["wipe_partials_on_stop"], False)

        # Validaciones iguales que Telegram (/usuario y /password).
        for payload in [
            {"action": "set_user", "value": "ab"},
            {"action": "set_user", "value": "con espacios"},
            {"action": "set_user", "value": "ñandu"},
            {"action": "set_password", "value": "corta"},
            {"action": "set_password", "value": "con espacios largos"},
        ]:
            status, _, data = act(payload)
            self.assertEqual(status, 400, payload)
            self.assertFalse(data["ok"])

        # Cambios a mano persisten en data/creds.json.
        status, _, state = act({"action": "set_user", "value": "invitado-panel"})
        self.assertEqual(status, 200, state)
        self.assertEqual(state["web_user"], "invitado-panel")
        status, _, state = act({"action": "set_password", "value": "clave-web-nueva-1"})
        self.assertEqual(status, 200, state)
        with open(os.path.join(app.data_dir, "creds.json")) as f:
            creds = json.load(f)
        self.assertEqual(creds, {"user": "invitado-panel", "password": "clave-web-nueva-1"})

        # Aleatorios: cambian y cumplen el formato de gen_user/gen_pass.
        status, _, state = act({"action": "random_both"})
        self.assertEqual(status, 200, state)
        self.assertNotEqual(state["web_user"], "invitado-panel")
        self.assertNotEqual(state["web_password"], "clave-web-nueva-1")
        self.assertEqual(len(state["web_password"]), 16)

        # Logout: la sesión admin deja de valer.
        status, _, _ = c.json("POST", "/admin/api/logout", {},
                              headers={"X-CSRF-Token": csrf})
        self.assertEqual(status, 200)
        self.assertEqual(c.json("GET", "/admin/api/state")[0], 401)

    def test_cambiar_credenciales_cierra_sesiones_web(self):
        app = self.start({
            "ADMIN_PANEL_ENABLED": "1",
            "ADMIN_USERNAME": "admin-prueba",
            "ADMIN_PASSWORD": "clave-admin-desechable",
        })
        admin = Client(app.base_url)
        _, _, state = admin.json("POST", "/admin/api/login",
                                 {"user": "admin-prueba", "pass": "clave-admin-desechable"})

        # Sesión web normal con las credenciales actuales.
        web = Client(app.base_url)
        form = urllib.parse.urlencode(
            {"user": state["web_user"], "pass": state["web_password"], "next": "/"}
        ).encode()
        req = urllib.request.Request(
            app.base_url + "/login", data=form,
            headers={"Content-Type": "application/x-www-form-urlencoded",
                     "Origin": app.base_url}, method="POST")
        try:
            with web.opener.open(req, timeout=5) as r:
                self.assertEqual(r.status, 303)
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 303)
        self.assertEqual(web.request("GET", "/")[0], 200)

        # Al cambiar la contraseña desde el panel, la sesión web se cierra
        # (mismo efecto que desde Telegram) pero la admin sigue viva.
        status, _, _ = admin.json(
            "POST", "/admin/api/action",
            {"action": "set_password", "value": "otra-clave-web-2"},
            headers={"X-CSRF-Token": state["csrf_token"]})
        self.assertEqual(status, 200)
        self.assertEqual(web.request("GET", "/")[0], 303)
        self.assertEqual(admin.json("GET", "/admin/api/state")[0], 200)


if __name__ == "__main__":
    unittest.main()
