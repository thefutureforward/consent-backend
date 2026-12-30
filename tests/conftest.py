# -*- coding: utf-8 -*-
"""Piezas comunes de la suite.

Levanta el backend DE VERDAD (backend.py, el mismo que va a Railway) en un
puerto libre y con una base de datos temporal, y da ayudantes para hablar con
su API, entrar al panel y abrir paginas de prueba en Chromium con el bundle
que de verdad se sirve (consent-banner.js).

Nada de esto toca la base ni los archivos del repo: la base vive en un
directorio temporal y las paginas de prueba se sirven desde el navegador
(page.route), sin escribir ningun .html en disco.
"""
import json
import os
import pathlib
import re
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

import pytest

RAIZ = pathlib.Path(__file__).resolve().parent.parent

# El backend lee estas variables AL IMPORTARSE (DATA_DIR, SCANNER_KEY), asi que
# se fijan antes del import. Las que cambian el comportamiento en produccion
# se quitan: las pruebas corren siempre con los valores por defecto.
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="optward-pruebas-")
os.environ["SCANNER_KEY"] = "clave-escaner-pruebas"
for _v in ("CONSENT_BORDE", "ADMIN_PASSWORD", "RAILWAY_ENVIRONMENT",
           "REGISTRO_ABIERTO", "SECURE_COOKIES"):
    os.environ.pop(_v, None)

sys.path.insert(0, str(RAIZ))
sys.path.insert(0, str(RAIZ / "escaner"))
import backend  # noqa: E402

backend.init_db()


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "navegador: necesita Chromium (Playwright). Se salta con -m 'not navegador'.")
    config.addinivalue_line(
        "markers", "lento: tarda mas de 30 s (el escaner recorre el sitio cuatro veces).")


# --------------------------------------------------------------------------
# Servidor
# --------------------------------------------------------------------------
def _puerto_libre():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class _Silencioso(backend.H):
    """El handler de siempre, sin escribir una linea por peticion en la salida
    de pytest. Los errores siguen saliendo (log_error no se toca)."""
    def log_message(self, *a):
        pass


@pytest.fixture(scope="session")
def base():
    from http.server import ThreadingHTTPServer
    ThreadingHTTPServer.allow_reuse_address = True
    puerto = _puerto_libre()
    srv = ThreadingHTTPServer(("127.0.0.1", puerto), _Silencioso)
    hilo = threading.Thread(target=srv.serve_forever, daemon=True)
    hilo.start()
    url = "http://localhost:%d" % puerto
    for _ in range(50):
        try:
            urllib.request.urlopen(url + "/dashboard", timeout=1)
            break
        except Exception:
            time.sleep(0.1)
    yield url
    srv.shutdown()


class Api:
    """Peticiones JSON al backend. Nunca lanza por un codigo HTTP: devuelve
    (status, cuerpo, cabeceras) y cada prueba decide que esperaba."""

    def __init__(self, base):
        self.base = base

    def __call__(self, ruta, cuerpo=None, cabeceras=None, cookie="", metodo=None):
        h = {"Content-Type": "application/json"}
        if cookie:
            h["Cookie"] = cookie
        h.update(cabeceras or {})
        data = json.dumps(cuerpo).encode() if cuerpo is not None else None
        req = urllib.request.Request(self.base + ruta, data=data, headers=h, method=metodo)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                raw, st, hd = r.read(), r.status, r.headers
        except urllib.error.HTTPError as e:
            raw, st, hd = e.read(), e.code, e.headers
        try:
            return st, json.loads(raw or b"{}"), hd
        except ValueError:
            return st, raw, hd


@pytest.fixture(autouse=True)
def _limitador_a_cero():
    """Todas las pruebas llegan desde 127.0.0.1, asi que el limitador por IP
    del backend las suma como si fueran un solo visitante: con la suite
    entera, el panel se queda sin logins (20 cada 5 min) y el escaner sin
    envios. Cada prueba empieza con el contador a cero, como un visitante
    nuevo. El limitador en si lo vigila test_api.py."""
    with backend._hits_lock:
        backend._hits.clear()
    yield


@pytest.fixture(scope="session")
def api(base):
    return Api(base)


@pytest.fixture(scope="session")
def admin(api):
    """Cookie de sesion del admin de la semilla (rol super)."""
    st, _, hd = api("/dash/login", {"username": "admin", "password": "admin"})
    assert st == 200, "no se pudo entrar como admin (%s)" % st
    return (hd.get("Set-Cookie") or "").split(";")[0]


CATEGORIAS = [
    {"id": "esenciales", "locked": True, "label": {"es": "Esenciales", "en": "Essential"},
     "desc": {"es": "Necesarias.", "en": "Required."}, "signals": ["security_storage"]},
    {"id": "analitica", "locked": False, "label": {"es": "Analitica", "en": "Analytics"},
     "desc": {"es": "Medicion.", "en": "Measurement."}, "signals": ["analytics_storage"]},
    {"id": "preferencias", "locked": False, "label": {"es": "Preferencias", "en": "Preferences"},
     "desc": {"es": "Videos.", "en": "Videos."}, "signals": ["personalization_storage"]},
    {"id": "marketing", "locked": False, "label": {"es": "Marketing", "en": "Marketing"},
     "desc": {"es": "Publicidad.", "en": "Ads."},
     "signals": ["ad_storage", "ad_user_data", "ad_personalization"], "sellOrShare": True},
]


def config_base(**extra):
    """La configuracion con la que se prueba el banner: cuatro categorias y
    reglas para los terceros que usan las paginas de prueba."""
    cfg = {
        "namespace": "pruebas", "defaultLanguage": "es", "autoDetectLanguage": True,
        "categories": CATEGORIAS, "hardBlocking": True, "cookieDiscovery": False,
        "autoBlock": [
            {"match": "youtube.com", "category": "preferencias"},
            {"match": "facebook.com", "category": "marketing"},
            {"match": "googletagmanager.com", "category": "analitica"},
            {"match": "rastreador.example", "category": "marketing"},
        ],
    }
    cfg.update(extra)
    return cfg


@pytest.fixture
def crear_sitio(api, admin):
    """crear_sitio(config=None, dominio='localhost') -> {'site_id', 'key'}.
    'localhost' porque las paginas de prueba se sirven desde el mismo origen
    que el backend, y asi el registro de consentimiento se acepta."""
    def _crear(config=None, dominio="localhost", nombre="Sitio de prueba"):
        st, s, _ = api("/dash/site/create", {"name": nombre, "domain": dominio}, cookie=admin)
        assert st == 200, s
        if config is not None:
            st, r, _ = api("/dash/site/save", {"site_id": s["site_id"], "config": config}, cookie=admin)
            assert st == 200, r
        return {"site_id": s["site_id"], "key": s["publicKey"]}
    return _crear


# --------------------------------------------------------------------------
# Navegador
# --------------------------------------------------------------------------
@pytest.fixture(scope="session")
def pw():
    sp = pytest.importorskip("playwright.sync_api")
    p = sp.sync_playwright().start()
    yield p
    p.stop()


@pytest.fixture(scope="session")
def chromium(pw):
    b = pw.chromium.launch(args=["--disable-dev-shm-usage"])
    yield b
    b.close()


EMULADORES = {
    "escritorio-es": dict(viewport={"width": 1366, "height": 800}, locale="es-ES"),
    "escritorio-en": dict(viewport={"width": 1366, "height": 800}, locale="en-US"),
    "pixel5-es": "Pixel 5",
    "iphone13-es": "iPhone 13",
}

TERCEROS = re.compile(
    r"https://([a-z0-9-]+\.)*(youtube\.com|facebook\.com|facebook\.net|"
    r"googletagmanager\.com|rastreador\.example)/.*")


class Pagina:
    """Una pagina de prueba en Chromium. Registra lo que sale hacia terceros
    (sin red real: se responde desde aqui) y lo que se escribe en la consola."""

    def __init__(self, ctx, base):
        self.ctx, self.base = ctx, base
        self.pedidas, self.consola, self.errores = [], [], []
        ctx.route(TERCEROS, self._tercero)
        self.page = ctx.new_page()
        self.page.on("console", lambda m: self.consola.append((m.type, m.text)))
        self.page.on("pageerror", lambda e: self.errores.append(str(e)))

    def _tercero(self, ruta, peticion):
        self.pedidas.append(peticion.url)
        if "/tr" in peticion.url or peticion.url.endswith(".gif"):
            ruta.fulfill(status=200, content_type="image/gif", body=b"GIF89a")
        elif "googletagmanager.com/gtag/js" in peticion.url:
            ruta.fulfill(status=200, content_type="application/javascript",
                         body="window.__gtagCargado = (window.dataLayer||[]).length;")
        elif peticion.url.endswith(".js"):
            ruta.fulfill(status=200, content_type="application/javascript", body="")
        else:
            ruta.fulfill(status=200, content_type="text/html", body="<p>tercero</p>")

    def depura(self):
        """Modo depuracion de Optward: sin el, la consola calla."""
        self.ctx.add_init_script("try{localStorage.setItem('optward_debug','1')}catch(e){}")
        return self

    def abre(self, cabeza, cuerpo="", espera=2500):
        """Sirve una pagina en el MISMO origen que el backend sin escribirla
        en disco, y la abre."""
        url = self.base + "/__pruebas/pagina.html"
        html = ("<!doctype html><html><head><meta charset=utf-8>" + cabeza +
                "</head><body style='margin:0;font-family:sans-serif'><h1>Pagina de prueba</h1>" +
                cuerpo + "</body></html>")
        self.page.route(url, lambda r, q: r.fulfill(status=200, content_type="text/html", body=html))
        self.page.goto(url, wait_until="domcontentloaded")
        self.page.wait_for_timeout(espera)
        return self

    def sombra(self, js):
        """Evalua js con `sr` = shadowRoot del banner."""
        return self.page.evaluate(
            "() => { var h = document.getElementById('consent-banner-host');"
            " var sr = h && h.shadowRoot; if (!sr) return null; " + js + " }")

    def pulsa(self, accion):
        self.sombra("var b = sr.querySelector(\"[data-a='%s']\"); if (b) b.click(); return !!b;" % accion)

    def caja(self, selector):
        return self.sombra(
            "var n = sr.querySelector(%s); if (!n) return null; var c = n.getBoundingClientRect();"
            " if (!(c.width || c.height)) return null;"
            " return {l: c.left, t: c.top, r: c.right, b: c.bottom, txt: (n.innerText || '').trim()};"
            % json.dumps(selector))

    def errores_consent(self):
        return [t for k, t in self.consola if k == "error" and "[consent]" in t]


def solapan(a, b):
    return bool(a and b) and not (
        a["r"] <= b["l"] or a["l"] >= b["r"] or a["b"] <= b["t"] or a["t"] >= b["b"])


@pytest.fixture
def abrir(pw, chromium, base):
    """abrir(emulador='escritorio-es') -> Pagina, que se cierra sola."""
    abiertas = []

    def _abrir(emulador="escritorio-es", **ctx_extra):
        e = EMULADORES[emulador]
        opciones = dict(pw.devices[e], locale="es-ES") if isinstance(e, str) else dict(e)
        opciones.update(ctx_extra)
        ctx = chromium.new_context(**opciones)
        abiertas.append(ctx)
        return Pagina(ctx, base)

    yield _abrir
    for c in abiertas:
        c.close()


@pytest.fixture
def panel(chromium, base):
    """panel(lang='en', zona='America/Guayaquil', site_id=None) -> page con la
    sesion del admin abierta. Por defecto en ingles, que es el idioma base."""
    abiertos = []

    def _panel(lang="en", zona="America/Guayaquil", site_id=None):
        ctx = chromium.new_context(viewport={"width": 1440, "height": 900},
                                   timezone_id=zona, locale="en-US")
        abiertos.append(ctx)
        pg = ctx.new_page()
        pg.errores = []
        pg.on("pageerror", lambda e: pg.errores.append(str(e)))
        pg.goto(base + "/dashboard", wait_until="domcontentloaded")
        pg.wait_for_timeout(400)
        pg.fill("#u", "admin")
        pg.fill("#p", "admin")
        pg.evaluate("() => login()")
        pg.wait_for_timeout(1400)
        pg.evaluate("(l) => setLang(l)", lang)
        if site_id:
            pg.evaluate("(s) => pickSite(s)", site_id)
            pg.wait_for_timeout(1200)
        return pg

    yield _panel
    for c in abiertos:
        c.close()


def ir(pg, pestana, sub=None, espera=900):
    pg.evaluate("(t) => openTab(t)", pestana)
    pg.wait_for_timeout(espera)
    if sub:
        pg.evaluate("(k) => ckIr(k)", sub)
        pg.wait_for_timeout(espera)


@pytest.fixture
def codigo_install(panel):
    """El codigo de la pestana Install, copiado del panel como lo copia un
    cliente: el snippet con el pre-bloqueador y la carga del bundle."""
    def _codigo(site_id):
        pg = panel("en", site_id=site_id)
        ir(pg, "instalar", espera=1200)
        return pg.evaluate("() => document.getElementById('snip').textContent")
    return _codigo
