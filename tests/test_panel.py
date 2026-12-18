# -*- coding: utf-8 -*-
"""El panel (dashboard.html) en Chromium, con la sesion del admin."""
import re
from datetime import datetime, timezone, timedelta

import pytest

import backend
from conftest import config_base, ir

pytestmark = pytest.mark.navegador

PESTANAS = ["resumen", "textos", "config", "instalar", "registros", "cookies"]
SUBS_COOKIES = ["categorias", "detectadas", "bloqueo", "borrado", "venta",
                "regiones", "deteccion", "gpc", "duro", "gcm", "version"]

# Palabras que solo pueden ser espanol sin traducir. Pocas y seguras: la
# prueba tiene que fallar por un texto que se escapo del diccionario, no por
# un nombre de cookie o un dominio.
ESPANOL = re.compile(r"\b(se sugiere|desconocida|confirmalo|Guardar clasificacion|Escanear el sitio|"
                     r"Vaciar inventario|Publicar en el sitio|coincide el prefijo|deducido por|"
                     r"Se estan perdiendo|no se guardaron|ninguno necesita|Estas reglas no se aplican|No se pudo)\b")


def texto(pg):
    return pg.evaluate("() => document.getElementById('tabbody').innerText")


def _registro_rechazado(api, s):
    api("/api/consent", {"site_id": s["site_id"], "choice": "all", "categories": {},
                         "version": "1", "language": "es", "page": "/"},
        cabeceras={"X-Api-Key": "pk_de_otro_sitio", "Origin": "https://cliente-real.com"})


# --- Nada revienta ----------------------------------------------------------
def test_todas_las_pestanas_abren_sin_errores_de_js(crear_sitio, panel):
    s = crear_sitio(config_base())
    pg = panel("en", site_id=s["site_id"])
    for t in PESTANAS:
        ir(pg, t)
    for sub in SUBS_COOKIES:
        ir(pg, "cookies", sub)
    assert pg.errores == []


def test_panel_en_ingles_sin_restos_en_espanol(api, crear_sitio, panel):
    """Varias rondas arreglaron frases que salian en espanol con el panel en
    ingles. Se recorren todas las pestanas buscando las que ya se escaparon."""
    s = crear_sitio(config_base(), dominio="cliente-real.com")
    _registro_rechazado(api, s)
    pg = panel("en", site_id=s["site_id"])
    restos = {}
    for t in PESTANAS:
        ir(pg, t)
        m = ESPANOL.findall(texto(pg))
        if m:
            restos[t] = m
    for sub in SUBS_COOKIES:
        ir(pg, "cookies", sub)
        m = ESPANOL.findall(texto(pg))
        if m:
            restos["cookies/" + sub] = m
    assert restos == {}


# --- Registros rechazados y borde (ronda 5) ---------------------------------
@pytest.mark.parametrize("lang,frase", [("es", "registros de consentimiento no se guardaron y tienen arreglo."),
                                        ("en", "consent records were not saved and can be fixed.")])
def test_aviso_de_rechazos_en_resumen_e_instalar(api, crear_sitio, panel, lang, frase):
    s = crear_sitio(config_base(), dominio="cliente-real.com")
    _registro_rechazado(api, s)
    pg = panel(lang, site_id=s["site_id"])
    for t in ("resumen", "instalar"):
        ir(pg, t)
        assert frase in texto(pg), t


def test_sin_rechazos_no_hay_aviso(crear_sitio, panel):
    s = crear_sitio(config_base())
    pg = panel("en", site_id=s["site_id"])
    ir(pg, "resumen")
    assert "were not saved" not in texto(pg)


@pytest.mark.parametrize("lang,frase", [("es", "Estas reglas no se aplican todavia."),
                                        ("en", "These rules do not apply yet.")])
def test_regiones_avisa_si_no_hay_borde(crear_sitio, panel, monkeypatch, lang, frase):
    monkeypatch.delenv("CONSENT_BORDE", raising=False)
    s = crear_sitio(config_base())
    pg = panel(lang, site_id=s["site_id"])
    ir(pg, "cookies", "regiones")
    assert frase in texto(pg)


def test_regiones_no_avisa_con_borde_declarado(crear_sitio, panel, monkeypatch):
    monkeypatch.setenv("CONSENT_BORDE", "cloudflare")
    s = crear_sitio(config_base())
    pg = panel("en", site_id=s["site_id"])
    ir(pg, "cookies", "regiones")
    assert "These rules do not apply yet." not in texto(pg)


# --- Horas en la zona de quien mira (ronda 3) --------------------------------
def test_las_horas_salen_en_la_zona_local(api, base, crear_sitio, panel):
    s = crear_sitio(config_base())
    st, r, _ = api("/api/consent", {"site_id": s["site_id"], "choice": "all", "categories": {},
                                    "version": "1", "language": "es", "page": "/"},
                   cabeceras={"X-Api-Key": s["key"], "Origin": base})
    assert st == 200
    c = backend.db()
    ts = c.execute("SELECT ts FROM consent_logs WHERE consent_id=?", (r["consent_id"],)).fetchone()["ts"]
    c.close()
    utc = datetime.strptime(ts[:16], "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)
    guayaquil = (utc - timedelta(hours=5)).strftime("%Y-%m-%d %H:%M")
    pg = panel("en", zona="America/Guayaquil", site_id=s["site_id"])
    ir(pg, "registros", espera=1500)
    t = texto(pg)
    assert guayaquil in t, (guayaquil, ts)
    assert utc.strftime("%Y-%m-%d %H:%M") not in t


# --- Escaner: placeholder con el dominio del cliente (ronda 3) ---------------
def test_el_escaner_propone_el_dominio_del_sitio(crear_sitio, panel):
    s = crear_sitio(config_base(), dominio="cliente-real.com")
    pg = panel("en", site_id=s["site_id"])
    ir(pg, "cookies", "detectadas")
    ph = pg.get_attribute("#esc-url", "placeholder")
    assert ph == "https://cliente-real.com/"
    assert "localhost" not in ph


# --- Comodin de la base abierta (reporte, error 3) ---------------------------
def test_comodin_sale_como_deducido_en_ambar(crear_sitio, panel):
    from test_backend import _un_comodin
    nombre = _un_comodin()
    if not nombre:
        pytest.skip("no hay comodines cargados")
    s = crear_sitio(config_base())
    c = backend.db()
    c.execute("INSERT INTO cookies_found(site_id,name,first_seen,last_seen,hits,status) VALUES(?,?,?,?,?,?)",
              (s["site_id"], nombre, backend.now(), backend.now(), 3, "nueva"))
    c.commit(); c.close()
    pg = panel("en", site_id=s["site_id"])
    ir(pg, "cookies", "detectadas", espera=1500)
    fila = pg.evaluate("""() => { var n = document.querySelector('.sug-deducida');
        return n ? {txt: n.innerText, fondo: getComputedStyle(n).backgroundColor} : null; }""")
    assert fila, "la sugerencia por comodin no se marco como deducida"
    assert fila["fondo"] == "rgb(255, 244, 229)"
    assert "prefix" in fila["txt"] and "coincide" not in fila["txt"]


# --- Enlace de exclusion: la nota pide un <a> (reporte, error 8) -------------
def test_la_nota_del_enlace_de_exclusion_pide_un_a(crear_sitio, panel):
    s = crear_sitio(config_base())
    pg = panel("en", site_id=s["site_id"])
    ir(pg, "cookies", "venta")
    t = texto(pg)
    assert "<a href='#' data-consent-optout></a>" in t
    assert "not a <span>" in t


# --- La version del consentimiento se guarda (ronda 3) -----------------------
def test_la_version_del_consentimiento_se_publica(api, admin, crear_sitio, panel):
    s = crear_sitio(config_base())
    pg = panel("en", site_id=s["site_id"])
    ir(pg, "cookies", "version")
    pg.fill("#ck-grupo input[type=text]", "2026-11")
    pg.dispatch_event("#ck-grupo input[type=text]", "input")
    pg.evaluate("() => saveCfg()")
    pg.wait_for_timeout(1500)
    st, d, _ = api("/dash/site/get?site_id=" + s["site_id"], cookie=admin)
    assert st == 200
    assert d["config"].get("consentVersion") == "2026-11"
    assert pg.errores == []


# --- Selector de sitios con muchos sitios -----------------------------------
def test_el_menu_de_sitios_no_se_sale_de_la_pantalla(crear_sitio, panel):
    """Con 12 o mas sitios la lista se salia por abajo y los ultimos (y
    "+ Nuevo sitio") no se podian alcanzar."""
    sitios = [crear_sitio(config_base(), nombre="Sitio de prueba %02d" % i) for i in range(25)]
    ultimo = sitios[-1]["site_id"]
    pg = panel("en", site_id=ultimo)
    pg.set_viewport_size({"width": 1440, "height": 700})
    pg.evaluate("() => toggleMenu()")
    pg.wait_for_timeout(300)
    m = pg.evaluate("""() => {
        const menu = document.querySelector('.site-menu'), lista = menu.querySelector('.site-list');
        const add = menu.querySelector('.add').getBoundingClientRect();
        const sel = menu.querySelector('.opt.sel').getBoundingClientRect();
        const caja = lista.getBoundingClientRect();
        return {fondo: menu.getBoundingClientRect().bottom, alto: innerHeight,
                desborda: lista.scrollHeight > lista.clientHeight,
                add_visible: add.top >= 0 && add.bottom <= innerHeight,
                sel_visible: sel.top >= caja.top - 1 && sel.bottom <= caja.bottom + 1}; }""")
    assert m["fondo"] <= m["alto"], m
    assert m["desborda"], "con 25 sitios la lista deberia hacer scroll"
    assert m["add_visible"] and m["sel_visible"], m
    pg.mouse.move(400, 300)
    pg.mouse.wheel(0, 3000)
    pg.wait_for_timeout(200)
    assert pg.evaluate("() => document.querySelector('.site-menu .site-list').scrollTop") > 0
    pg.evaluate("(s) => pickSite(s)", sitios[0]["site_id"])
    pg.wait_for_timeout(800)
    assert pg.errores == []


# --- Cancelar un escaneo desde el panel -------------------------------------
@pytest.mark.parametrize("lang,boton", [("es", "Cancelar escaneo"), ("en", "Cancel scan")])
def test_el_panel_deja_cancelar_un_escaneo_en_cola(api, admin, crear_sitio, panel, lang, boton):
    s = crear_sitio(config_base())
    api("/dash/site/scan", {"site_id": s["site_id"], "url": "https://x.example/"}, cookie=admin)
    pg = panel(lang, site_id=s["site_id"])
    ir(pg, "cookies", "detectadas", espera=1500)
    assert pg.is_disabled("#btn-escanear")
    b = pg.locator("#btn-cancelar-escaneo")
    assert b.inner_text().strip() == boton
    b.click()
    pg.wait_for_timeout(1200)
    assert not pg.is_disabled("#btn-escanear")
    assert pg.locator("#btn-cancelar-escaneo").count() == 0
    st, e, _ = api("/dash/site/scan/estado?site_id=" + s["site_id"], cookie=admin)
    assert e["rows"][0]["estado"] == "cancelado"
    assert pg.errores == []


# --- Ignorar un origen de rechazos desde el panel ---------------------------
@pytest.mark.parametrize("lang,boton,aviso", [("es", "Ignorar", "ninguno necesita que hagas nada"),
                                               ("en", "Ignore", "none of them need action from you")])
def test_ignorar_un_origen_quita_el_aviso_rojo(api, crear_sitio, panel, lang, boton, aviso):
    s = crear_sitio(config_base(), dominio="cliente-real.com")
    api("/api/consent", {"site_id": s["site_id"], "choice": "all", "categories": {}, "version": "1",
                         "language": "es", "page": "/"},
        cabeceras={"X-Api-Key": s["key"], "Origin": "https://preview-9.vercel.app"})
    pg = panel(lang, site_id=s["site_id"])
    ir(pg, "resumen", espera=1200)
    assert aviso in texto(pg)
    pg.get_by_role("button", name=boton, exact=True).click()
    pg.wait_for_timeout(1500)
    t = texto(pg)
    assert aviso not in t
    assert "preview-9.vercel.app" in t          # sigue visible como ignorado, con su "deshacer"
    pg.get_by_role("link", name=("dejar de ignorar" if lang == "es" else "stop ignoring")).click()
    pg.wait_for_timeout(1500)
    assert aviso in texto(pg)
    assert pg.errores == []


# --- Arreglos del QA de diciembre ------------------------------------------
def test_autorizar_un_dominio_desde_el_aviso(api, crear_sitio, panel):
    s = crear_sitio(config_base(), dominio="cliente-real.com")
    api("/api/consent", {"site_id": s["site_id"], "choice": "all", "categories": {}, "version": "1",
                         "language": "es", "page": "/"},
        cabeceras={"X-Api-Key": s["key"], "Origin": "https://tienda.cliente-real.es"})
    pg = panel("es", site_id=s["site_id"])
    ir(pg, "resumen", espera=1200)
    t = texto(pg)
    assert "Parece tuyo" in t and "tienda.cliente-real.es" in t
    pg.once("dialog", lambda d: d.accept())
    pg.get_by_role("button", name="Autorizar", exact=True).click()
    pg.wait_for_timeout(1500)
    assert "Parece tuyo" not in texto(pg)
    c = backend.db()
    dom = c.execute("SELECT domain FROM sites WHERE site_id=?", (s["site_id"],)).fetchone()["domain"]
    c.close()
    assert "tienda.cliente-real.es" in dom
    assert pg.errores == []


def test_un_origen_con_comilla_no_rompe_el_panel(crear_sitio, panel):
    s = crear_sitio(config_base(), dominio="cliente-real.com")
    c = backend.db()
    c.execute("INSERT INTO registros_rechazados(site_id,ts,motivo,origen) VALUES(?,?,?,?)",
              (s["site_id"], backend.now(), "dominio", "a');window.__pwn=1;('"))
    c.commit(); c.close()
    pg = panel("es", site_id=s["site_id"])
    ir(pg, "resumen", espera=1200)
    pg.get_by_role("button", name="Ignorar", exact=True).click()
    pg.wait_for_timeout(1200)
    assert pg.evaluate("() => window.__pwn") is None
    assert pg.errores == []


@pytest.mark.parametrize("lang,titulo,boton", [("es", "Descargar todos los registros", "Descargar CSV"),
                                               ("en", "Download all records", "Download CSV")])
def test_registros_ofrece_csv(crear_sitio, panel, lang, titulo, boton):
    s = crear_sitio(config_base())
    pg = panel(lang, site_id=s["site_id"])
    ir(pg, "registros")
    assert titulo in texto(pg)
    with pg.expect_download() as d:
        pg.get_by_role("button", name=boton, exact=True).click()
    assert d.value.suggested_filename.endswith(".csv")


def test_comprobar_instalacion_rechaza_otra_web(crear_sitio, panel):
    s = crear_sitio(config_base(), dominio="cliente-real.com")
    pg = panel("en", site_id=s["site_id"])
    ir(pg, "instalar")
    assert "Check the installation" in texto(pg)
    pg.fill("#inst-url", "https://otra-web.com")
    pg.get_by_role("button", name="Check", exact=True).click()
    pg.wait_for_timeout(1200)
    t = pg.inner_text("#inst-res")
    assert "authorized domains" in t
    assert pg.errores == []
