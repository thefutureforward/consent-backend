# -*- coding: utf-8 -*-
"""smoke-test-fase3.py, el de siempre, contra el servidor de las pruebas.

Se sigue pudiendo correr a mano contra cualquier backend:
    python smoke-test-fase3.py http://localhost:8000 ruta/a/backend.db"""
import pathlib
import subprocess
import sys

import backend
from conftest import config_base

RAIZ = pathlib.Path(__file__).resolve().parent.parent


def test_smoke_fase3(base, crear_sitio):
    crear_sitio(config_base())          # el smoke necesita al menos un sitio
    r = subprocess.run([sys.executable, str(RAIZ / "smoke-test-fase3.py"), base, backend.DB],
                       capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-2000:]
