# -*- coding: utf-8 -*-
"""La API del backend, contra el servidor real. Sin navegador."""
import json
import pathlib

import pytest

import backend
from conftest import config_base

RAIZ = pathlib.Path(__file__).resolve().parent.parent


def registro(site_id):
    return {"site_id": site_id, "choice": "all", "categories": {"analitica": True},
            "version": "1", "language": "es", "page": "/"}


# --- Pais del visitante (reporte, error 2) -----------------------------------
def test_config_ignora_cf_ipcountry_sin_borde(api, crear_sitio, monkeypatch):
    """El caso del reporte: curl -H "CF-IPCountry: ES" devolvia country: ES."""
    monkeypatch.delenv("CONSENT_BORDE", raising=False)
    s = crear_sitio(config_base())
    st, cfg, _ = api("/api/config?site_id=" + s["site_id"], cabeceras={"CF-IPCountry": "ES"})
    assert st == 200
    assert not cfg.get("_region", {}).get("country")


def test_config_con_borde_declarado_si_lee_el_pais(api, crear_sitio, monkeypatch):
    monkeypatch.setenv("CONSENT_BORDE", "cloudflare")
    s = crear_sitio(config_base())
    _, cfg, _ = api("/api/config?site_id=" + s["site_id"],
                    cabeceras={"CF-IPCountry": "ES", "X-Geo-Country": "US"})
    assert cfg.get("_region", {}).get("country") == "ES"


def test_registro_no_guarda_una_region_que_nadie_verifico(api, base, crear_sitio, monkeypatch):
    monkeypatch.delenv("CONSENT_BORDE", raising=False)
    s = crear_sitio(config_base())
    st, r, _ = api("/api/consent", registro(s["site_id"]),
                   cabeceras={"X-Api-Key": s["key"], "Origin": base, "CF-IPCountry": "ES"})
    assert st == 200, r
    c = backend.db()
    fila = c.execute("SELECT region, region_fuente FROM consent_logs WHERE consent_id=?",
                     (r["consent_id"],)).fetchone()
    c.close()
    assert (fila["region"], fila["region_fuente"]) == ("", "")


# --- Registros rechazados (reporte, error 5; ronda 5) ------------------------
def _rechazos(site_id):
    c = backend.db()
    filas = [dict(f) for f in c.execute(
        "SELECT motivo, origen FROM registros_rechazados WHERE site_id=?", (site_id,))]
    c.close()
    return filas


def test_registros_rechazados_se_anotan_y_llegan_al_panel(api, admin, crear_sitio):
    s = crear_sitio(config_base(), dominio="cliente-real.com")
    st1, _, _ = api("/api/consent", registro(s["site_id"]),
                    cabeceras={"X-Api-Key": "pk_de_otro_sitio", "Origin": "https://cliente-real.com"})
    st2, _, _ = api("/api/consent", registro(s["site_id"]),
                    cabeceras={"X-Api-Key": s["key"], "Origin": "https://copia-sin-permiso.net"})
    assert (st1, st2) == (401, 403)
    motivos = sorted(f["motivo"] for f in _rechazos(s["site_id"]))
    assert motivos == ["clave", "dominio"]

    st, d, _ = api("/dash/site/get?site_id=" + s["site_id"], cookie=admin)
    assert st == 200
    assert d["rechazos"]["total"] == 2
    assert d["borde"] == ""


def test_un_site_id_inexistente_no_llena_la_tabla(api, base):
    st, _, _ = api("/api/consent", registro("site_NOEXISTE"),
                   cabeceras={"X-Api-Key": "pk_x", "Origin": base})
    assert st == 401
    assert _rechazos("site_NOEXISTE") == []


def test_los_rechazos_tienen_tope_por_hora(api, crear_sitio, monkeypatch):
    """La clave publica va en el HTML de todos los clientes: sin tope,
    cualquiera podria llenar la tabla a mano."""
    monkeypatch.setattr(backend, "TOPE_RECHAZOS_HORA", 3)
    s = crear_sitio(config_base(), dominio="cliente-real.com")
    for _ in range(6):
        api("/api/consent", registro(s["site_id"]),
            cabeceras={"X-Api-Key": "pk_malo", "Origin": "https://cliente-real.com"})
    assert len(_rechazos(s["site_id"])) == 3


# --- Cuentas y datos --------------------------------------------------------
def test_un_usuario_normal_no_ve_sitios_de_otra_cuenta(api, admin, crear_sitio):
    ajeno = crear_sitio(config_base())
    st, _, _ = api("/dash/users/create", {"username": "normal_pruebas", "password": "clave-larga-1",
                                          "role": "user"}, cookie=admin)
    assert st in (200, 400)  # 400 = ya existia de otra prueba
    st, _, hd = api("/dash/login", {"username": "normal_pruebas", "password": "clave-larga-1"})
    assert st == 200
    normal = (hd.get("Set-Cookie") or "").split(";")[0]
    for ruta in ("/dash/site/get?site_id=", "/dash/site/logs?site_id="):
        assert api(ruta + ajeno["site_id"], cookie=normal)[0] == 401
    assert api("/dash/site/save", {"site_id": ajeno["site_id"], "config": {"x": 1}},
               cookie=normal)[0] == 401


def test_la_base_de_datos_no_se_sirve(api):
    assert api("/backend.db")[0] != 200


def test_registro_de_consentimientos_append_only():
    """Ningun UPDATE ni DELETE sobre consent_logs, salvo una excepcion conocida
    y PENDIENTE DE DECIDIR: borrar un sitio borra sus registros. Si aparece
    cualquier otra, esta prueba falla."""
    code = (RAIZ / "backend.py").read_text(encoding="utf-8").lower()
    code = code.replace('c.execute("delete from consent_logs where site_id=?", (site_id,))', "", 1)
    assert "update consent_logs" not in code
    assert "delete from consent_logs" not in code


# --- Escaneo (ronda 2) ------------------------------------------------------
def _cola(api, cuerpo):
    return api("/api/scan/cola", cuerpo, cabeceras={"X-Scanner-Key": "clave-escaner-pruebas"})


@pytest.mark.parametrize("estado,foto,se_guarda", [
    ("parcial", {"v": 1, "muro": False, "parcial": True, "terceros": [], "recibieron": {}, "cookies": []}, False),
    ("muro", {"v": 1, "muro": True, "parcial": False, "terceros": [], "recibieron": {}, "cookies": []}, False),
    ("hecho", {"v": 1, "muro": False, "parcial": False, "terceros": ["t.example"], "recibieron": {}, "cookies": []}, True),
])
def test_solo_un_escaneo_completo_deja_foto_para_comparar(api, crear_sitio, estado, foto, se_guarda):
    """Una foto a medias compara lo que no se miro como si hubiera
    desaparecido: de ahi salian avisos en pareja."""
    s = crear_sitio(config_base())
    c = backend.db()
    c.execute("INSERT INTO scan_jobs(site_id,url,paginas,estado,pedido,quien) VALUES(?,?,?,?,?,?)",
              (s["site_id"], "https://x.example/", 1, "pendiente", backend.now(), "pruebas"))
    c.commit(); c.close()
    st, r, _ = _cola(api, {"accion": "tomar"})
    assert st == 200 and r.get("job"), r
    job = r["job"]
    _cola(api, {"accion": "terminar", "id": job["id"], "token": job.get("token") or "",
                "estado": estado, "resumen": "x", "informe": "", "datos": foto})
    c = backend.db()
    fila = c.execute("SELECT estado, datos FROM scan_jobs WHERE id=?", (job["id"],)).fetchone()
    c.close()
    assert fila["estado"] == estado
    assert (fila["datos"] is not None) == se_guarda


# --- Limitador por IP -------------------------------------------------------
def test_el_login_se_limita_por_ip(api):
    """conftest pone el limitador a cero en cada prueba: esta comprueba que,
    dentro de una prueba, sigue cortando."""
    tope = backend.LIMITES["login"][0]
    estados = [api("/dash/login", {"username": "nadie", "password": "x"})[0] for _ in range(tope + 2)]
    assert estados[0] == 401
    assert estados[-1] == 429


# --- Cancelar escaneos ------------------------------------------------------
def test_cancelar_un_escaneo_libera_el_sitio_y_el_worker_tardio_no_lo_pisa(api, admin, crear_sitio):
    """Un escaneo pedido sin worker se quedaba en cola para siempre, y el panel
    no deja pedir otro mientras haya uno abierto: el sitio quedaba bloqueado."""
    s = crear_sitio(config_base())
    st, r, _ = api("/dash/site/scan", {"site_id": s["site_id"], "url": "https://x.example/"}, cookie=admin)
    assert st == 200 and r["estado"] == "pendiente"
    # El worker lo toma (queda "corriendo") y tarda.
    st, t, _ = _cola(api, {"accion": "tomar"})
    job = t["job"]; assert job and job["id"] == r["id"]
    st, c, _ = api("/dash/site/scan/cancelar", {"site_id": s["site_id"]}, cookie=admin)
    assert st == 200 and c["cancelados"] == 1
    # El latido le dice que pare, y su resultado tardio se ignora.
    assert _cola(api, {"accion": "sigo", "id": job["id"], "token": job["token"]})[1]["vivo"] is False
    st, fin, _ = _cola(api, {"accion": "terminar", "id": job["id"], "token": job["token"],
                              "estado": "hecho", "resumen": "tarde", "informe": "", "datos": None})
    assert fin["ignorado"] is True
    st, e, _ = api("/dash/site/scan/estado?site_id=" + s["site_id"], cookie=admin)
    assert e["rows"][0]["estado"] == "cancelado"
    # Y se puede pedir otro.
    st, r2, _ = api("/dash/site/scan", {"site_id": s["site_id"], "url": "https://x.example/"}, cookie=admin)
    assert st == 200 and not r2.get("ya_estaba") and r2["id"] != r["id"]
    api("/dash/site/scan/cancelar", {"site_id": s["site_id"]}, cookie=admin)


def test_no_se_cancela_el_escaneo_de_otra_cuenta(api, admin, crear_sitio):
    ajeno = crear_sitio(config_base())
    api("/dash/site/scan", {"site_id": ajeno["site_id"], "url": "https://x.example/"}, cookie=admin)
    api("/dash/users/create", {"username": "normal_cancela", "password": "clave-larga-1", "role": "user"}, cookie=admin)
    st, _, hd = api("/dash/login", {"username": "normal_cancela", "password": "clave-larga-1"})
    normal = (hd.get("Set-Cookie") or "").split(";")[0]
    assert api("/dash/site/scan/cancelar", {"site_id": ajeno["site_id"]}, cookie=normal)[0] == 401
    st, e, _ = api("/dash/site/scan/estado?site_id=" + ajeno["site_id"], cookie=admin)
    assert e["rows"][0]["estado"] == "pendiente"
    api("/dash/site/scan/cancelar", {"site_id": ajeno["site_id"]}, cookie=admin)


# --- Rechazos: pruebas locales e ignorados ----------------------------------
def test_los_rechazos_desde_localhost_no_cuentan(api, crear_sitio):
    """El aviso rojo se llenaba con rechazos de 127.0.0.1: el equipo probando
    en su maquina. No es un visitante real y no se puede arreglar."""
    s = crear_sitio(config_base(), dominio="cliente-real.com")
    # (localhost a secas no sirve aqui: es el host del propio backend de las
    # pruebas, y ese siempre esta permitido.)
    for origen in ("http://127.0.0.1:3000", "http://[::1]:5173", "http://app.localhost"):
        assert api("/api/consent", registro(s["site_id"]),
                   cabeceras={"X-Api-Key": s["key"], "Origin": origen})[0] == 403
    assert _rechazos(s["site_id"]) == []


def test_ignorar_un_origen_lo_quita_del_aviso_y_se_puede_deshacer(api, admin, crear_sitio):
    s = crear_sitio(config_base(), dominio="cliente-real.com")
    for origen in ("https://preview-123.vercel.app", "https://copia.net"):
        api("/api/consent", registro(s["site_id"]), cabeceras={"X-Api-Key": s["key"], "Origin": origen})
    st, r, _ = api("/dash/site/rechazos/ignorar", {"site_id": s["site_id"], "motivo": "dominio",
                                                   "origen": "preview-123.vercel.app"}, cookie=admin)
    assert st == 200
    d = api("/dash/site/get?site_id=" + s["site_id"], cookie=admin)[1]["rechazos"]
    assert d["total"] == 1 and [g["origen"] for g in d["grupos"]] == ["copia.net"]
    assert d["ignorados"] == [{"motivo": "dominio", "origen": "preview-123.vercel.app"}]
    # Se siguen anotando: ignorar solo cambia lo que muestra el panel.
    assert len(_rechazos(s["site_id"])) == 2
    api("/dash/site/rechazos/ignorar", {"site_id": s["site_id"], "motivo": "dominio",
                                        "origen": "preview-123.vercel.app", "deshacer": True}, cookie=admin)
    d = api("/dash/site/get?site_id=" + s["site_id"], cookie=admin)[1]["rechazos"]
    assert d["total"] == 2 and d["ignorados"] == []


def test_no_se_ignoran_rechazos_de_otra_cuenta(api, admin, crear_sitio):
    ajeno = crear_sitio(config_base(), dominio="cliente-real.com")
    api("/dash/users/create", {"username": "normal_ignora", "password": "clave-larga-1", "role": "user"}, cookie=admin)
    _, _, hd = api("/dash/login", {"username": "normal_ignora", "password": "clave-larga-1"})
    normal = (hd.get("Set-Cookie") or "").split(";")[0]
    assert api("/dash/site/rechazos/ignorar", {"site_id": ajeno["site_id"], "motivo": "dominio",
                                               "origen": "x.net"}, cookie=normal)[0] == 401


# --- Escaneo con dominio sin https:// ------------------------------------------
@pytest.mark.parametrize("escrito,esperado", [
    ("fcm.com", "https://fcm.com"),
    ("  www.fcm.com/servicios ", "https://www.fcm.com/servicios"),
    ("//fcm.com", "https://fcm.com"),
    ("http://localhost:8080/", "http://localhost:8080/"),
    ("HTTPS://fcm.com", "HTTPS://fcm.com"),
])
def test_el_escaneo_encola_una_url_navegable(api, admin, crear_sitio, escrito, esperado):
    """Escribir "fcm.com" en el campo del escaneo lo encolaba tal cual y el
    worker fallaba con "Cannot navigate to invalid URL"."""
    s = crear_sitio(config_base())
    st, r, _ = api("/dash/site/scan", {"site_id": s["site_id"], "url": escrito}, cookie=admin)
    assert st == 200 and r["url"] == esperado
    st, t, _ = _cola(api, {"accion": "tomar"})
    assert t["job"]["url"] == esperado
    api("/dash/site/scan/cancelar", {"site_id": s["site_id"]}, cookie=admin)


def test_el_escaner_acepta_trabajos_viejos_sin_esquema(monkeypatch):
    """Trabajos que ya estaban en cola con "fcm.com" a secas."""
    import importlib, sys
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "escaner"))
    esc = importlib.import_module("escanear")
    vistas = []
    def corta(backend, site_id, callar):
        raise RuntimeError("basta")
    monkeypatch.setattr(esc, "config_remota", corta)
    monkeypatch.setattr(esc, "raiz", lambda h: vistas.append(h) or h)
    with pytest.raises(RuntimeError):
        esc.escanear("fcm.com", "site_x", "", "http://127.0.0.1:1", 1, callar=True)
    assert vistas == ["fcm.com"]


# --- Rechazos suaves: sin 4xx en la consola del cliente ------------------------
def test_rechazos_suaves_van_como_200_con_el_codigo_dentro(api, admin, crear_sitio):
    s = crear_sitio(config_base(), dominio="autorizado.example")
    cab = {"X-Api-Key": s["key"], "Origin": "https://otro.example"}
    cuerpo = {"site_id": s["site_id"], "choice": "all", "categories": {"analitica": True}}
    # Sin suave (bundles viejos): el 403 de siempre.
    st, r, _ = api("/api/consent", cuerpo, cabeceras=cab)
    assert st == 403
    # Con suave: 200 y el codigo dentro.
    st, r, _ = api("/api/consent", dict(cuerpo, suave=True), cabeceras=cab)
    assert st == 200 and r["rechazo"] == 403 and "consent_id" not in r
    # El rechazo suave se anota igual: el panel sigue avisando.
    st, g, _ = api("/dash/site/get?site_id=" + s["site_id"], cookie=admin)
    assert "otro.example" in json.dumps(g.get("rechazos")), g.get("rechazos")
    st, r, _ = api("/api/cookies", {"site_id": s["site_id"], "suave": True, "cookies": []}, cabeceras=cab)
    assert st == 200 and r["rechazo"] == 403
    st, r, _ = api("/api/consent", dict(cuerpo, suave=True), cabeceras={"X-Api-Key": "mala"})
    assert st == 200 and r["rechazo"] == 401
    st, r, _ = api("/api/config?site_id=site_NOEXISTE&suave=1")
    assert st == 200 and r["rechazo"] == 404
    st, r, _ = api("/api/config?site_id=site_NOEXISTE")
    assert st == 404
    # Desde el dominio bueno, con suave, se guarda normal.
    st, r, _ = api("/api/consent", dict(cuerpo, suave=True),
                   cabeceras={"X-Api-Key": s["key"], "Origin": "https://autorizado.example"})
    assert st == 200 and r.get("consent_id") and "rechazo" not in r
