# -*- coding: utf-8 -*-
"""La API del backend, contra el servidor real. Sin navegador."""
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
