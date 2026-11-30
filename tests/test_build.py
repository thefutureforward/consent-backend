# -*- coding: utf-8 -*-
"""El bundle que se sirve (consent-banner.js y dist/) sale de core.js tal cual.

En una ronda se toco core.js y no se reconstruyo: el arreglo estaba en el
codigo pero no en lo que recibian los visitantes. Esta prueba reconstruye en
una copia y compara byte a byte con lo que hay en el repo.

Necesita node y las dependencias (npm ci en packages/forward-consent). Si no
estan, se salta; con EXIGIR_BUILD=1 (lo pone el workflow) falla en su lugar."""
import os
import pathlib
import shutil
import subprocess

import pytest

RAIZ = pathlib.Path(__file__).resolve().parent.parent
PAQUETE = RAIZ / "packages" / "forward-consent"
SALIDAS = ["consent-banner.esm.js", "consent-banner.umd.js", "consent-banner.min.js", "react.esm.js"]


def _falta(motivo):
    if os.environ.get("EXIGIR_BUILD") == "1":
        pytest.fail(motivo)
    pytest.skip(motivo)


@pytest.fixture(scope="module")
def reconstruido(tmp_path_factory):
    if not shutil.which("node"):
        _falta("no hay node")
    if not (PAQUETE / "node_modules" / "esbuild").exists():
        _falta("faltan las dependencias: npm ci en packages/forward-consent")
    tmp = tmp_path_factory.mktemp("build")
    copia = tmp / "forward-consent"
    shutil.copytree(PAQUETE, copia, symlinks=True,
                    ignore=shutil.ignore_patterns("dist", "node_modules"))
    os.symlink(PAQUETE / "node_modules", copia / "node_modules")
    destino = tmp / "backend"
    destino.mkdir()
    r = subprocess.run(["node", "build.js"], cwd=copia, capture_output=True, text=True,
                       env=dict(os.environ, BACKEND_DIR=str(destino)), timeout=180)
    assert r.returncode == 0, r.stdout + r.stderr
    return copia / "dist", destino


@pytest.mark.parametrize("nombre", SALIDAS)
def test_dist_esta_al_dia_con_src(reconstruido, nombre):
    dist, _ = reconstruido
    assert (dist / nombre).read_bytes() == (PAQUETE / "dist" / nombre).read_bytes(), (
        "dist/%s no corresponde a src/. Reconstruye: cd packages/forward-consent && "
        "BACKEND_DIR=../.. npm run build" % nombre)


def test_consent_banner_servido_esta_al_dia(reconstruido):
    _, destino = reconstruido
    assert (destino / "consent-banner.js").read_bytes() == (RAIZ / "consent-banner.js").read_bytes(), (
        "consent-banner.js (lo que reciben los visitantes) no corresponde a core.js. "
        "Reconstruye: cd packages/forward-consent && BACKEND_DIR=../.. npm run build")
