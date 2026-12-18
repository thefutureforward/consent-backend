# -*- coding: utf-8 -*-
"""Arreglos del QA de diciembre de 2026. Todos del lado del servidor y del
panel: ninguno exige tocar el bundle ni volver a pegar el codigo en los
sitios ya instalados."""
import json
import types

import pytest

import backend
from conftest import config_base


def registro(site_id, **extra):
    d = {"site_id": site_id, "choice": "all", "categories": {"analitica": True},
         "version": "1", "language": "es", "page": "/"}
    d.update(extra)
    return d


# --- C1. IP del visitante -----------------------------------------------------
class _Cab(dict):
    def get(self, k, d=None):
        return dict.get(self, k, d)


def _handler(par, cabeceras):
    return types.SimpleNamespace(client_address=(par, 0), headers=_Cab(cabeceras))


@pytest.fixture
def con_proxy(monkeypatch):
    monkeypatch.setattr(backend, "CONFIAR_PROXY", True)


def test_ip_sin_proxy_ignora_cabeceras(monkeypatch):
    monkeypatch.setattr(backend, "CONFIAR_PROXY", False)
    h = _handler("203.0.113.9", {"X-Forwarded-For": "1.2.3.4", "CF-Connecting-IP": "5.6.7.8"})
    assert backend.ip_cliente(h) == "203.0.113.9"


@pytest.mark.parametrize("cab", [
    # Railway pone el borde de Cloudflare en X-Real-IP y en X-Forwarded-For.
    {"X-Real-IP": "104.22.1.2", "X-Forwarded-For": "104.22.1.2"},
    # ...o anade un salto interno suyo al final.
    {"X-Real-IP": "172.68.4.5", "X-Forwarded-For": "172.68.4.5, 100.64.0.7"},
    # ...o solo X-Forwarded-For.
    {"X-Forwarded-For": "1.2.3.4, 162.158.9.9"},
])
def test_ip_por_cloudflare_es_la_del_visitante(con_proxy, cab):
    cab = dict(cab, **{"CF-Connecting-IP": "190.152.10.20"})
    assert backend.ip_cliente(_handler("100.64.0.3", cab)) == "190.152.10.20"


def test_ip_directo_a_railway_usa_x_real_ip(con_proxy):
    """Sin Cloudflare en la cadena, CF-Connecting-IP no vale y el primer valor
    de X-Forwarded-For (que escribe el cliente) tampoco."""
    h = _handler("100.64.0.3", {"X-Real-IP": "181.39.5.6", "X-Forwarded-For": "1.2.3.4, 181.39.5.6",
                                "CF-Connecting-IP": "9.9.9.9"})
    assert backend.ip_cliente(h) == "181.39.5.6"


def test_ip_nunca_una_interna(con_proxy):
    """Una IP interna juntaria a todos los visitantes y el limitador los
    cortaria a la vez."""
    h = _handler("100.64.0.3", {"X-Real-IP": "100.64.0.9", "X-Forwarded-For": "181.39.5.6, 100.64.0.9"})
    assert backend.ip_cliente(h) == "181.39.5.6"


def test_ipv6_de_cloudflare(con_proxy):
    h = _handler("100.64.0.3", {"X-Real-IP": "2606:4700:10::1", "CF-Connecting-IP": "2800:bf0:1::5"})
    assert backend.ip_cliente(h) == "2800:bf0:1::5"


def test_diagnostico_ip_solo_para_super(api, admin):
    assert api("/dash/diagnostico-ip")[0] == 401
    st, d, _ = api("/dash/diagnostico-ip", cookie=admin)
    assert st == 200 and d["ip_que_se_guarda"] == "127.0.0.1"


# --- C2. El registro solo acepta lo que manda el banner ------------------------
@pytest.mark.parametrize("cambio", [
    {"choice": "hola"},
    {"choice": None},
    {"categories": "no-dict"},
    {"categories": {"analitica": "si"}},
    {"categories": {"": True}},
    {"consent_id": "x" * 200},
])
def test_registro_invalido_se_rechaza_y_se_anota(api, crear_sitio, cambio):
    # Un dominio de verdad: los rechazos desde localhost no se anotan.
    s = crear_sitio(config_base(), dominio="ejemplo.com")
    st, r, _ = api("/api/consent", registro(s["site_id"], **cambio),
                   cabeceras={"X-Api-Key": s["key"], "Origin": "https://ejemplo.com"})
    assert st == 400, r
    c = backend.db()
    motivos = [f["motivo"] for f in c.execute(
        "SELECT motivo FROM registros_rechazados WHERE site_id=?", (s["site_id"],))]
    n = c.execute("SELECT COUNT(*) FROM consent_logs WHERE site_id=?", (s["site_id"],)).fetchone()[0]
    c.close()
    assert motivos == ["formato"] and n == 0


@pytest.mark.parametrize("choice", ["all", "all-gpc", "none", "custom", "gpc"])
def test_las_decisiones_del_banner_se_aceptan(api, base, crear_sitio, choice):
    s = crear_sitio(config_base())
    st, r, _ = api("/api/consent", registro(s["site_id"], choice=choice,
                                            categories={"esenciales": True, "analítica": False}),
                   cabeceras={"X-Api-Key": s["key"], "Origin": base})
    assert st == 200, r


# --- I1. Aviso de rechazos: total real y tipo de cada origen --------------------
def test_aviso_de_rechazos_cuenta_todo_y_clasifica(api, admin, crear_sitio):
    s = crear_sitio(config_base(), dominio="ejemplo.com")
    origenes = {"https://staging.ejemplo.net": 3, "https://ejemplo-com.translate.goog": 2,
                "https://copia.xyz": 1, "https://ejemplo.com.mx": 2, "https://a.otra.org": 1,
                "https://b.otra.org": 1, "https://c.otra.org": 1, "https://d.otra.org": 1}
    for o, n in origenes.items():
        for _ in range(n):
            st, _, _ = api("/api/consent", registro(s["site_id"]),
                           cabeceras={"X-Api-Key": s["key"], "Origin": o})
            assert st == 403
    api("/api/consent", registro(s["site_id"]),
        cabeceras={"X-Api-Key": "pk_viejo", "Origin": "https://ejemplo.com"})
    st, d, _ = api("/dash/site/get?site_id=" + s["site_id"], cookie=admin)
    r = d["rechazos"]
    assert r["total"] == sum(origenes.values()) + 1           # antes: solo 5 grupos
    tipos = {g["origen"]: g["tipo"] for g in r["grupos"]}
    assert tipos["staging.ejemplo.net"] == "tuyo"
    assert tipos["ejemplo.com.mx"] == "tuyo"
    assert tipos["ejemplo-com.translate.goog"] == "de_paso"
    assert tipos["copia.xyz"] == "ajeno"
    assert tipos["ejemplo.com"] == "clave"
    assert r["grupos"][0]["tipo"] == "clave"                  # lo arreglable, primero
    assert r["accionables"] == 3 + 2 + 1

    # Autorizar un dominio lo saca del aviso aunque sus rechazos sigan en la ventana.
    st, _, _ = api("/dash/site/domain", {"site_id": s["site_id"],
                                         "domain": "ejemplo.com,staging.ejemplo.net"}, cookie=admin)
    assert st == 200
    _, d, _ = api("/dash/site/get?site_id=" + s["site_id"], cookie=admin)
    assert "staging.ejemplo.net" not in [g["origen"] for g in d["rechazos"]["grupos"]]
    assert d["rechazos"]["total"] == sum(origenes.values()) + 1 - 3


# --- I2. Sesiones con caducidad -------------------------------------------------
def test_sesion_vieja_caduca(api, monkeypatch):
    st, _, hd = api("/dash/login", {"username": "admin", "password": "admin"})
    ck = (hd.get("Set-Cookie") or "")
    assert "Max-Age=" in ck
    cookie = ck.split(";")[0]
    assert api("/dash/me", cookie=cookie)[0] == 200
    c = backend.db()
    c.execute("UPDATE sessions SET created_at=? WHERE token=?",
              (backend.hace(dias=backend.SESION_DIAS + 1), cookie.split("=", 1)[1]))
    c.commit(); c.close()
    assert api("/dash/me", cookie=cookie)[0] == 401


# --- I3 y M5. Cabeceras ---------------------------------------------------------
def test_cabeceras_de_seguridad_y_cors(api, admin, crear_sitio):
    st, _, h = api("/dashboard")
    assert h.get("X-Frame-Options") == "SAMEORIGIN"
    assert "frame-ancestors 'self'" in h.get("Content-Security-Policy", "")
    assert h.get("X-Content-Type-Options") == "nosniff"
    assert h.get("Access-Control-Allow-Origin") is None       # el panel no se llama desde fuera
    _, _, h = api("/dash/me", cookie=admin)
    assert h.get("Access-Control-Allow-Origin") is None
    s = crear_sitio(config_base())
    _, _, h = api("/api/config?site_id=" + s["site_id"])
    assert h.get("Access-Control-Allow-Origin") == "*"        # el banner lo necesita
    _, _, h = api("/consent-banner.js")
    assert h.get("Access-Control-Allow-Origin") == "*"


# --- M4. Tope del cuerpo --------------------------------------------------------
def test_cuerpo_enorme_se_corta(base):
    """Se mira solo la cabecera: el servidor responde 413 sin leer el cuerpo."""
    import http.client
    from urllib.parse import urlparse
    u = urlparse(base)
    con = http.client.HTTPConnection(u.hostname, u.port, timeout=10)
    con.putrequest("POST", "/api/consent")
    con.putheader("Content-Type", "application/json")
    con.putheader("Content-Length", str(backend.MAX_CUERPO + 10))
    con.endheaders()
    assert con.getresponse().status == 413
    con.close()


# --- I4. cookiePatterns de texto se sirven con su categoria ----------------------
def test_patrones_de_texto_se_sirven_por_categoria(api, crear_sitio):
    s = crear_sitio(config_base(cookiePatterns=["_ga", "_gcl", {"match": "_fbp", "category": "marketing"},
                                                "mi_cookie"]))
    _, cfg, _ = api("/api/config?site_id=" + s["site_id"])
    assert cfg["cookiePatterns"] == [
        {"match": "_ga", "category": "analitica"},
        {"match": "_gcl", "category": "marketing"},
        {"match": "_fbp", "category": "marketing"},
        "mi_cookie"]


def test_sin_patrones_se_mandan_los_de_siempre_con_categoria(api, crear_sitio):
    s = crear_sitio(config_base())
    _, cfg, _ = api("/api/config?site_id=" + s["site_id"])
    assert {"match": "_gcl", "category": "marketing"} in cfg["cookiePatterns"]


def test_lo_guardado_no_se_toca(api, admin, crear_sitio):
    s = crear_sitio(config_base(cookiePatterns=["_gcl"]))
    _, d, _ = api("/dash/site/get?site_id=" + s["site_id"], cookie=admin)
    assert d["config"]["cookiePatterns"] == ["_gcl"]


# --- I5. Codigo instalado frente a config ---------------------------------------
def test_guardar_avisa_si_cambia_el_codigo(api, admin, crear_sitio):
    s = crear_sitio(config_base())
    cfg = config_base()
    st, r, _ = api("/dash/site/save", {"site_id": s["site_id"], "config": cfg}, cookie=admin)
    assert r["codigo_cambiado"] is False
    cfg["gcm"] = {"mode": "advanced"}
    _, r, _ = api("/dash/site/save", {"site_id": s["site_id"], "config": cfg}, cookie=admin)
    assert r["codigo_cambiado"] is True
    cfg["colors"] = {"accent": "#123456"}                      # solo apariencia
    _, r, _ = api("/dash/site/save", {"site_id": s["site_id"], "config": cfg}, cookie=admin)
    assert r["codigo_cambiado"] is False


HTML = ('<html><head><script>window.__consentConfig={siteId:"%s",apiBase:"https://optward.com",'
        'consentVersion:"2026-12"%s};%s</script><script src="https://optward.com/consent-banner.js">'
        '</script>%s</head></html>')


def _estados(res):
    return [(x["estado"], x["texto"][:40]) for x in res]


def test_comprobacion_detecta_modo_avanzado_sin_config():
    html = HTML % ("site_a", "", "window.__consentDefaultSet=true;", "")
    res = backend.comprueba_instalacion(html, "site_a", {"consentVersion": "2026-12"})
    assert any(x["estado"] == "aviso" and "modo avanzado" in x["texto"] for x in res)
    assert all(x.get("texto_en") for x in res)


def test_comprobacion_detecta_config_avanzada_con_codigo_basico():
    html = HTML % ("site_a", "", "", "")
    res = backend.comprueba_instalacion(html, "site_a", {"gcm": {"mode": "advanced"}})
    assert any(x["estado"] == "error" and "modo avanzado" in x["texto"] for x in res)


def test_comprobacion_detecta_otro_sitio_y_orden():
    html = ('<script async src="https://www.googletagmanager.com/gtag/js?id=G-1"></script>' +
            HTML % ("site_b", "", "", ""))
    res = backend.comprueba_instalacion(html, "site_a", {})
    textos = " ".join(x["texto"] for x in res)
    assert "OTRO sitio" in textos and "ANTES" in textos and "escrita en el HTML" in textos


def test_comprobacion_detecta_reglas_desfasadas():
    reglas = ',autoBlock:[{"match":"youtube.com","category":"preferencias"}]'
    html = HTML % ("site_a", reglas, "", "")
    cfg = {"autoBlock": [{"match": "youtube.com", "category": "preferencias"},
                         {"match": "doubleclick.net", "category": "marketing"}]}
    res = backend.comprueba_instalacion(html, "site_a", cfg)
    assert any(x["estado"] == "error" and "doubleclick.net" in x["texto"] for x in res)
    cfg["autoBlock"].pop()
    res = backend.comprueba_instalacion(html, "site_a", cfg)
    assert any(x["estado"] == "ok" and "regla" in x["texto"] for x in res)


def test_comprobacion_avisa_de_etiquetas_escritas_con_regla():
    hs = '<script id="hs-script-loader" async defer src="//js.hs-scripts.com/1.js"></script>'
    neutra = '<script type="text/plain" data-consent-src="https://js.hs-scripts.com/2.js"></script>'
    noscript = '<noscript><img src="https://px.ads.linkedin.com/x.gif"></noscript>'
    html = HTML % ("site_a", "", "", hs + neutra + noscript)
    cfg = {"autoBlock": [{"match": "js.hs-scripts.com", "category": "marketing"},
                         {"match": "ads.linkedin.com", "category": "marketing"}]}
    res = backend.comprueba_instalacion(html, "site_a", cfg)
    avisos = [x["texto"] for x in res if "escritas en el HTML" in x["texto"]]
    assert len(avisos) == 1 and "js.hs-scripts.com (marketing)" in avisos[0]
    assert "linkedin" not in avisos[0]                        # dentro de <noscript> no se pide
    res = backend.comprueba_instalacion(HTML % ("site_a", "", "", neutra), "site_a", cfg)
    assert not [x for x in res if "escritas en el HTML" in x["texto"]]


def test_comprobacion_lee_reglas_aunque_haya_otra_clave_detras():
    """El codigo antiguo de edgnyc.com lleva consentMode despues de autoBlock."""
    reglas = ',autoBlock:[{"match":"googletagmanager.com","category":"analitica"}],consentMode:{"enabled":false}'
    html = HTML % ("site_a", reglas, "", "")
    cfg = {"autoBlock": [{"match": "googletagmanager.com", "category": "analitica"}]}
    res = backend.comprueba_instalacion(html, "site_a", cfg)
    assert not [x for x in res if x["estado"] == "error"]
    assert any(x["estado"] == "ok" and "regla" in x["texto"] for x in res)


def test_comprobacion_sin_optward():
    res = backend.comprueba_instalacion("<html></html>", "site_a", {})
    assert res[0]["estado"] == "error"


def test_comprobacion_solo_en_dominios_del_sitio(api, admin, crear_sitio):
    s = crear_sitio(config_base(), dominio="ejemplo.com")
    st, r, _ = api("/dash/site/instalacion?site_id=%s&url=https://otra-web.com" % s["site_id"],
                   cookie=admin)
    assert st == 400


# --- I6. Exportar registros ------------------------------------------------------
def test_exportar_csv(api, admin, base, crear_sitio):
    s = crear_sitio(config_base())
    for ch in ("all", "none", "custom"):
        api("/api/consent", registro(s["site_id"], choice=ch, language="=1+1"),
            cabeceras={"X-Api-Key": s["key"], "Origin": base})
    st, raw, h = api("/dash/site/logs.csv?site_id=" + s["site_id"], cookie=admin)
    assert st == 200 and "attachment" in h.get("Content-Disposition", "")
    txt = raw.decode("utf-8-sig") if isinstance(raw, bytes) else json.dumps(raw)
    filas = txt.strip().splitlines()
    assert len(filas) == 1 + 3
    assert filas[0].startswith("fecha_utc,decision")
    assert ",'=1+1," in txt                                  # Excel no la ejecuta
    st, _, _ = api("/dash/site/logs.csv?site_id=" + s["site_id"])
    assert st == 401
    st, raw, _ = api("/dash/site/logs.csv?site_id=%s&desde=2999-01-01" % s["site_id"], cookie=admin)
    assert len(raw.decode("utf-8-sig").strip().splitlines()) == 1
