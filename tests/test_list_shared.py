#!/usr/bin/env python3
"""Pruebas del listado de /compartir: se ignoran los metadatos del NAS
(@eaDir con los stream de Synology, ficheros ocultos, #recycle) y no se
pueden pedir por nombre los ficheros ignorados."""
import importlib.util
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_app(share):
    os.environ["SHARE_DIR"] = share
    os.environ.setdefault("DEST_DIR", os.path.join(share, "destino"))
    os.environ.setdefault("DATA_DIR", os.path.join(share, "data"))
    spec = importlib.util.spec_from_file_location("efs_app_listado", os.path.join(ROOT, "app.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class ListSharedTest(unittest.TestCase):
    def test_ignora_metadatos_synology(self):
        with tempfile.TemporaryDirectory() as t:
            share = os.path.join(t, "compartir")
            os.makedirs(os.path.join(share, "@eaDir"))
            for rel in ("Monster - S01E01.mkv", "@eaDir/Monster - S01E01.mkv@SynoEAStream",
                        ".oculto", "#recycle/viejo.mkv"):
                p = os.path.join(share, rel)
                os.makedirs(os.path.dirname(p), exist_ok=True)
                with open(p, "w") as f:
                    f.write("x")
            mod = load_app(share)
            self.assertEqual([f["path"] for f in mod.list_shared()], ["Monster - S01E01.mkv"])
            self.assertIsNone(mod.resolve_shared("@eaDir/Monster - S01E01.mkv@SynoEAStream"))
            self.assertIsNone(mod.resolve_shared("#recycle/viejo.mkv"))
            self.assertIsNotNone(mod.resolve_shared("Monster - S01E01.mkv"))


if __name__ == "__main__":
    unittest.main()
