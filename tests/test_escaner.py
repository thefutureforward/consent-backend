# -*- coding: utf-8 -*-
"""El escaner (escaner/escanear.py) contra un sitio local de juguete.

Abre Chromium cuatro veces por escaneo, asi que va marcado como lento."""
import functools
import http.server
import threading

import pytest

import backend
from conftest import config_base, _puerto_libre

pytestmark = [pytest.mark.navegador, pytest.mark.lento]

escanear = pytest.importorskip("escanear")

PAGINA = (b"<!doctype html><html><head><meta charset=utf-8><title>Tienda de prueba</title></head>"
          b"<body><h1>Tienda de prueba</h1><p>Hola.</p>"
          b"<script>document.cookie='pruebas_carrito=1; path=/';</script></body></html>")


@pytest.fixture(scope="module")
def sitio(tmp_path_factory):
    raiz = tmp_path_factory.mktemp("sitio")
    (raiz / "index.html").write_bytes(PAGINA)

    class Callado(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass

    puerto = _puerto_libre()
    srv = http.server.ThreadingHTTPServer(
        ("127.0.0.1", puerto), functools.partial(Callado, directory=str(raiz)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield "http://localhost:%d/" % puerto
    srv.shutdown()


def _escanea(base, s, url):
    """En un hilo aparte: el escaner abre su propio sync_playwright, y en el
    hilo principal ya hay uno abierto (el de las pruebas del banner y el
    panel). Playwright no deja abrir dos en el mismo hilo."""
    salida = {}

    def correr():
        try:
            salida["r"] = escanear.escanear(url, s["site_id"], s["key"], base, 1, callar=True)
        except BaseException as e:      # se relanza en el hilo de la prueba
            salida["e"] = e

    h = threading.Thread(target=correr)
    h.start()
    h.join(300)
    if "e" in salida:
        raise salida["e"]
    return salida["r"]


def test_sitio_normal_termina_hecho_y_llega_al_inventario(base, crear_sitio, sitio):
    s = crear_sitio(config_base())
    resumen, estado, _informe, foto = _escanea(base, s, sitio)
    assert estado == "hecho", resumen
    assert foto["parcial"] is False and foto["muro"] is False
    assert "pruebas_carrito" in foto["cookies"]
    c = backend.db()
    filas = [r["name"] for r in c.execute("SELECT name FROM cookies_found WHERE site_id=?", (s["site_id"],))]
    c.close()
    assert "pruebas_carrito" in filas


def test_sitio_inalcanzable_es_error_y_no_limpio(base, crear_sitio):
    """Antes un dominio que no cargaba quedaba "hecho, sin hallazgos": un sitio
    que no se pudo mirar se pintaba como limpio."""
    s = crear_sitio(config_base())
    resumen, estado, _i, _f = _escanea(base, s, "http://localhost:%d/" % _puerto_libre())
    assert estado == "error", resumen
    assert "no se pudo cargar" in resumen


def test_un_escenario_que_falla_deja_el_escaneo_parcial(base, crear_sitio, sitio, monkeypatch):
    original = escanear.pasada

    def pasada(b, url, etiqueta, *a, **k):
        if etiqueta == "gpc":
            raise RuntimeError("fallo provocado por la prueba")
        return original(b, url, etiqueta, *a, **k)

    monkeypatch.setattr(escanear, "pasada", pasada)
    s = crear_sitio(config_base())
    resumen, estado, _i, foto = _escanea(base, s, sitio)
    assert estado == "parcial", resumen
    assert "PARCIAL" in resumen and "gpc" in resumen
    assert foto["parcial"] is True
