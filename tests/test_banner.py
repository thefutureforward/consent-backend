# -*- coding: utf-8 -*-
"""El banner en Chromium, con el consent-banner.js que de verdad sirve el
backend y el codigo de Install copiado del panel, como lo instala un cliente.

Si el bundle servido no se reconstruyo despues de tocar core.js, estas son
las pruebas que lo notan (ademas de test_build.py)."""
import json

import pytest

from conftest import config_base, ir, solapan

pytestmark = pytest.mark.navegador

OPT_OUT = {"enabled": True, "style": "single", "render": True, "icon": "/favicon.ico"}


def solo_bundle(base, site_id):
    """Instalacion sin el codigo de Install: solo la configuracion y el bundle."""
    return ('<script>window.__consentConfig=' + json.dumps({"siteId": site_id, "apiBase": base}) +
            ';</script><script async src="/consent-banner.js"></script>')


# --- Nada sale antes de aceptar (ronda 4) ------------------------------------
def test_la_etiqueta_de_google_de_install_espera_al_consentimiento(
        crear_sitio, codigo_install, panel, abrir):
    """El bloque de la tarjeta "Etiqueta de Google": antes de aceptar no sale
    nada hacia Google, y al aceptar, gtag('config') llega a la cola DESPUES del
    consent update (si llega antes, Google configura sin saber el
    consentimiento: de ahi salia el ga-audiences de EDG)."""
    s = crear_sitio(config_base(consentMode={"enabled": True, "mode": "advanced"}))
    snippet = codigo_install(s["site_id"])
    pg = panel("en", site_id=s["site_id"])
    ir(pg, "instalar", espera=1200)
    pg.fill("#gtag-id", "G-PRUEBA1234")
    pg.dispatch_event("#gtag-id", "input")
    pg.wait_for_timeout(300)
    etiqueta = pg.evaluate("() => document.getElementById('gtag-code').textContent")
    assert 'data-consent-src=' in etiqueta and ' src="' not in etiqueta

    p = abrir().abre(snippet + etiqueta)
    assert p.pedidas == [], "salio hacia Google antes de aceptar: %s" % p.pedidas
    p.pulsa("accept")
    p.page.wait_for_timeout(2500)
    assert any("gtag/js?id=G-PRUEBA1234" in u for u in p.pedidas)
    cola = p.page.evaluate("""() => (window.dataLayer || []).map(function (a) {
        try { return Array.prototype.slice.call(a).slice(0, 2).map(String).join(' '); }
        catch (e) { return ''; } })""")
    upd = next(i for i, x in enumerate(cola) if x.startswith("consent update"))
    cfg = next(i for i, x in enumerate(cola) if x.startswith("config G-PRUEBA1234"))
    assert upd < cfg, cola


# --- Titulo CPRA (reporte, error 6) -----------------------------------------
@pytest.mark.parametrize("emulador", ["escritorio-es", "escritorio-en", "pixel5-es", "iphone13-es"])
def test_titulo_cpra_literal_en_todos_los_idiomas(crear_sitio, abrir, base, emulador):
    """El art. 7015 fija "Your Privacy Choices": no se traduce."""
    s = crear_sitio(config_base(optOut=OPT_OUT))
    p = abrir(emulador).abre(solo_bundle(base, s["site_id"]))
    enlace = p.sombra("var a = sr.querySelector('.cb-optout');"
                      " return a ? {t: (a.innerText || '').trim(), aria: a.getAttribute('aria-label')} : null;")
    assert enlace, "no se pinto el enlace de exclusion"
    assert enlace["t"] == "Your Privacy Choices"
    assert enlace["aria"].startswith("Your Privacy Choices")


# --- El enlace flotante no tapa el banner (reporte, error 7) -----------------
@pytest.mark.parametrize("emulador", ["escritorio-es", "pixel5-es", "iphone13-es"])
def test_enlace_flotante_no_tapa_el_banner(crear_sitio, abrir, base, emulador):
    s = crear_sitio(config_base(optOut=OPT_OUT))
    p = abrir(emulador).abre(solo_bundle(base, s["site_id"]))
    enlace, banner = p.caja(".cb-optout"), p.caja(".cb-banner")
    personalizar = p.caja("[data-a='manage']")
    assert enlace and banner
    assert not solapan(enlace, banner)
    assert not solapan(enlace, personalizar)
    p.pulsa("accept")
    p.page.wait_for_timeout(1500)
    assert p.sombra("var a = sr.querySelector('.cb-optout'); return a && !a.hasAttribute('data-cb-tapado');")


# --- Marcador del contenido bloqueado (reporte, error 12) --------------------
@pytest.mark.parametrize("emulador", ["escritorio-en", "pixel5-es"])
def test_marcador_con_el_codigo_de_install(crear_sitio, codigo_install, abrir, emulador):
    """Con el codigo de Install el iframe quedaba como un recuadro gris, sin
    texto ni boton. Tambien los anadidos despues."""
    s = crear_sitio(config_base())
    cuerpo = ('<iframe src="https://www.youtube.com/embed/abc" width="560" height="315"></iframe>'
              '<div id="caja"></div><script>setTimeout(function(){var f=document.createElement("iframe");'
              'f.src="https://www.youtube.com/embed/despues";f.width=560;f.height=315;'
              'document.getElementById("caja").appendChild(f);},1500);</script>')
    p = abrir(emulador).abre(codigo_install(s["site_id"]), cuerpo, espera=4000)
    marcadores = p.page.evaluate("""() => Array.from(document.querySelectorAll('[data-consent-ph]'))
        .map(m => ({txt: (m.innerText || '').trim(), boton: !!m.querySelector('button')}))""")
    assert len(marcadores) == 2, marcadores
    assert all(m["boton"] and "youtube.com" in m["txt"] for m in marcadores)
    p.page.evaluate("() => document.querySelector('[data-consent-ph] button').click()")
    p.page.wait_for_timeout(2000)
    fuentes = p.page.evaluate("() => Array.from(document.querySelectorAll('iframe')).map(f => f.getAttribute('src'))")
    assert any(f and "youtube.com/embed/abc" in f for f in fuentes), fuentes


# --- Fallos que antes eran silenciosos (reporte, error 5; ronda 1) ------------
def test_site_id_inexistente_avisa_en_la_consola(crear_sitio, codigo_install, abrir):
    s = crear_sitio(config_base())
    snippet = codigo_install(s["site_id"]).replace(s["site_id"], "site_NOEXISTE")
    gancho = "<script>window.__LOGS=[];window.__consentLog=function(k,d){window.__LOGS.push(String(d))};</script>"
    p = abrir("escritorio-en").depura().abre(gancho + snippet)
    logs = p.page.evaluate("() => window.__LOGS")
    assert not any("Config remota cargada" in x for x in logs), logs
    assert any("NO se esta guardando" in e for e in p.errores_consent()), p.consola


@pytest.mark.parametrize("estado,frase", [(401, "clave publica"), (403, "dominio")])
def test_registro_rechazado_avisa_en_la_consola(crear_sitio, abrir, base, estado, frase):
    s = crear_sitio(config_base())
    p = abrir("escritorio-es").depura()
    p.ctx.route("**/api/consent", lambda r, q: r.fulfill(
        status=estado, content_type="application/json", body='{"error":"x"}'))
    p.abre(solo_bundle(base, s["site_id"]))
    p.pulsa("accept")
    p.page.wait_for_timeout(1800)
    assert any(frase in e for e in p.errores_consent()), p.consola


def test_sin_red_no_se_avisa_como_si_fuera_un_rechazo(crear_sitio, abrir, base):
    """Un visitante sin conexion no es un codigo mal pegado: no se grita."""
    s = crear_sitio(config_base())
    p = abrir("escritorio-es").depura()
    p.ctx.route("**/api/consent", lambda r, q: r.abort("internetdisconnected"))
    p.abre(solo_bundle(base, s["site_id"]))
    p.pulsa("accept")
    p.page.wait_for_timeout(1800)
    assert not any("clave publica" in e or "dominio" in e for e in p.errores_consent())


# --- Fugas de lo escrito en el HTML (reporte, error 4; ronda 5) --------------
CUERPO_FUGAS = ('<img src="https://www.facebook.com/tr?id=1&ev=PageView" width="1" height="1">'
                '<iframe src="https://www.youtube.com/embed/abc" width="400" height="225"></iframe>')


def test_con_install_avisa_del_img_que_salio_y_no_del_iframe_cortado(crear_sitio, codigo_install, abrir):
    """El <img> lo pide el navegador al leer el HTML: no se puede evitar, pero
    se avisa. El iframe lo corta el pre-bloqueador al nacer: avisar de el
    seria un aviso falso.

    Ojo con lo que se mide: Chrome EMPIEZA la navegacion del iframe al leerlo
    y el pre-bloqueador la aborta (net::ERR_ABORTED). Segun por donde va el
    parser, a veces la peticion ya llego a la capa de red cuando se aborta
    (en las pruebas, 1 de cada 4 veces aprox.), asi que "nadie la pidio" no
    es estable. Lo que si es estable, y lo que importa, es que el iframe
    nunca carga: ningun marco llega a ser de youtube.com."""
    s = crear_sitio(config_base())
    p = abrir("escritorio-es").depura().abre(codigo_install(s["site_id"]), CUERPO_FUGAS, espera=3500)
    fugas = p.page.evaluate("() => window.__consentFugas ? window.__consentFugas() : null")
    assert any("facebook.com/tr" in f for f in fugas), fugas
    assert not any("youtube.com" in f for f in fugas), fugas
    marcos = [f.url for f in p.page.frames]
    assert not any("youtube.com" in u for u in marcos), marcos
    assert p.page.evaluate("() => document.querySelector('iframe').getAttribute('data-consent-src')")
    assert any("YA habia lanzado" in e for e in p.errores_consent())


def test_solo_con_el_bundle_tambien_avisa_del_iframe_que_navego(crear_sitio, abrir, base):
    s = crear_sitio(config_base())
    p = abrir("escritorio-es").abre(solo_bundle(base, s["site_id"]), CUERPO_FUGAS, espera=3500)
    fugas = p.page.evaluate("() => window.__consentFugas ? window.__consentFugas() : null")
    assert any("youtube.com/embed/abc" in u for u in p.pedidas)
    assert any("youtube.com/embed/abc" in f for f in fugas), fugas


def test_lo_anadido_despues_no_sale_y_no_se_avisa(crear_sitio, codigo_install, abrir):
    s = crear_sitio(config_base())
    cuerpo = ('<script>setTimeout(function(){var i=new Image();i.src="https://www.facebook.com/tr?id=1&ev=Later";'
              'try{fetch("https://www.facebook.com/tr?id=1&ev=Fetch")}catch(e){}'
              'try{navigator.sendBeacon("https://www.facebook.com/tr?id=1&ev=Beacon")}catch(e){}},1500);</script>')
    p = abrir("escritorio-es").abre(codigo_install(s["site_id"]), cuerpo, espera=3500)
    assert p.pedidas == [], p.pedidas
    assert p.page.evaluate("() => window.__consentFugas ? window.__consentFugas() : []") == []


# --- Evento para GTM al decidir -----------------------------------------------
def _eventos(p):
    return p.page.evaluate("""() => (window.dataLayer || [])
        .filter(x => x && !Array.isArray(x) && x.event === 'optward_consent')
        .map(x => [x.optward_choice, x.optward_categories])""")


@pytest.mark.parametrize("boton,choice,analitica", [("accept", "all", True), ("reject", "none", False)])
def test_evento_optward_consent_al_decidir(crear_sitio, codigo_install, abrir, boton, choice, analitica):
    """Las etiquetas de GTM con "Requerir consentimiento adicional" necesitan un
    activador para dispararse en la pagina donde se acepta."""
    s = crear_sitio(config_base())
    codigo = codigo_install(s["site_id"])
    p = abrir().abre(codigo, "", espera=2000)
    assert _eventos(p) == []                         # sin decidir: ningun evento
    p.pulsa(boton)
    p.page.wait_for_timeout(800)
    ev = _eventos(p)
    assert len(ev) == 1 and ev[0][0] == choice
    assert ("analitica" in ev[0][1]) is analitica
    # Segunda visita con la decision guardada: no se repite (dispararia dos veces).
    p.abre(codigo, "", espera=2000)
    assert _eventos(p) == []


# --- La consola del cliente calla salvo en modo depuracion -------------------
def test_sin_depuracion_optward_no_escribe_en_la_consola(crear_sitio, codigo_install, abrir, base):
    """Un cliente abria DevTools y veia errores rojos de Optward por una etiqueta
    mal escrita y un dominio sin autorizar. Eso va al panel, no a la consola."""
    s = crear_sitio(config_base())
    p = abrir("escritorio-es")
    p.ctx.route("**/api/consent", lambda r, q: r.fulfill(
        status=403, content_type="application/json", body='{"error":"x"}'))
    p.abre(codigo_install(s["site_id"]), CUERPO_FUGAS, espera=3500)
    p.pulsa("accept")
    p.page.wait_for_timeout(1800)
    nuestros = [(k, t) for k, t in p.consola if "[consent]" in t]
    assert nuestros == [], nuestros


def test_la_etiqueta_que_sale_antes_llega_a_los_avisos_del_panel(crear_sitio, codigo_install, abrir, api, admin):
    s = crear_sitio(config_base())
    abrir("escritorio-es").abre(codigo_install(s["site_id"]), CUERPO_FUGAS, espera=3500)
    st, r, _ = api("/dash/site/avisos?site_id=" + s["site_id"], cookie=admin)
    tipos = {x["tipo"]: x for x in r.get("instalacion", [])}
    assert "etiqueta_tarde" in tipos, r
    assert "facebook.com/tr" in tipos["etiqueta_tarde"]["detalle"]


def test_en_un_dominio_sin_autorizar_la_consola_queda_limpia(crear_sitio, codigo_install, abrir, base, api, admin):
    """La pagina se sirve desde 127.0.0.1 y el backend es localhost: para el
    servidor es otro dominio, no autorizado. Lo que veia el cliente: 'Failed to load resource: 403' de /api/consent y
    /api/cookies, que el navegador pinta en rojo y ningun script puede callar.
    El bundle pide respuestas suaves y el panel se sigue enterando."""
    s = crear_sitio(config_base(), dominio="cliente-autorizado.example")
    snippet = codigo_install(s["site_id"])
    p = abrir("escritorio-es")
    # Chrome pide permiso para que una pagina hable con otra direccion local.
    for permiso in (["local-network-access"], ["loopback-network"], ["local-network"]):
        try:
            p.ctx.grant_permissions(permiso); break
        except Exception:
            pass
    todo, respuestas = [], []
    p.page.on("response", lambda r: respuestas.append(r) if "/api/consent" in r.url else None)
    p.page.on("console", lambda m: todo.append((m.type, m.text, (m.location or {}).get("url", ""))))
    url = base.replace("localhost", "127.0.0.1") + "/__pruebas/otro-dominio.html"
    html = ("<!doctype html><html><head><meta charset=utf-8>" + snippet +
            "</head><body><h1>Pagina</h1>" + CUERPO_FUGAS + "</body></html>")
    p.ctx.route(url, lambda r, q: r.fulfill(
        status=200, content_type="text/html", body=html))
    p.ctx.route("https://www.facebook.com/**", lambda r, q: r.fulfill(status=200, body=""))
    p.ctx.route("https://www.youtube.com/**", lambda r, q: r.fulfill(status=200, body=""))
    p.page.goto(url, wait_until="domcontentloaded")
    p.page.wait_for_timeout(3000)
    p.pulsa("accept")
    p.page.wait_for_timeout(2500)
    nuestros = [x for x in todo if "[consent]" in x[1] or base in x[2] or base in x[1]]
    assert nuestros == [], nuestros
    # El servidor si rechazo el registro (dominio no autorizado), solo que en suave.
    assert respuestas and all(r.status == 200 for r in respuestas)
    assert any((r.json() or {}).get("rechazo") == 403 for r in respuestas)
