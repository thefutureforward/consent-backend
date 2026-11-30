# -*- coding: utf-8 -*-
"""Logica del backend que no necesita servidor ni navegador. Rapidas."""
import re

import pytest

import backend


# --- Pais del visitante (reporte, error 2; ronda 5) -------------------------
CABECERAS = {"CF-IPCountry": "ES", "CF-Region-Code": "MD",
             "X-Geo-Country": "US", "X-Geo-Region": "TX"}


def test_sin_borde_no_se_lee_ninguna_cabecera(monkeypatch):
    """Railway no tiene borde delante: una cabecera de pais la escribe
    cualquiera con curl, y antes quedaba guardada como prueba."""
    monkeypatch.delenv("CONSENT_BORDE", raising=False)
    assert backend.procedencia(CABECERAS) == ("", "", "")
    assert backend.estado_borde() == ""


@pytest.mark.parametrize("valor", ["ninguno", "none", "off", "nombre-mal-escrito"])
def test_borde_desconocido_o_ninguno_no_lee_nada(monkeypatch, valor):
    """Un nombre de borde mal escrito no puede abrir la puerta a todas."""
    monkeypatch.setenv("CONSENT_BORDE", valor)
    assert backend.procedencia(CABECERAS)[0] == ""


def test_borde_declarado_solo_lee_su_cabecera_y_queda_verificado(monkeypatch):
    monkeypatch.setenv("CONSENT_BORDE", "cloudflare")
    assert backend.procedencia(CABECERAS) == ("ES", "MD", "CF-IPCountry")
    # El intento de colarse por la cabecera de otro proveedor no cuela.
    assert backend.procedencia({"X-Geo-Country": "US"})[0] == ""


def test_borde_todas_marca_lo_leido_como_no_verificado(monkeypatch):
    monkeypatch.setenv("CONSENT_BORDE", "todas")
    pais, _, fuente = backend.procedencia({"X-Geo-Country": "US"})
    assert (pais, fuente) == ("US", "X-Geo-Country?")


@pytest.mark.parametrize("valor", ["XX", "T1"])
def test_pais_desconocido_o_tor_no_cuenta(monkeypatch, valor):
    monkeypatch.setenv("CONSENT_BORDE", "cloudflare")
    assert backend.procedencia({"CF-IPCountry": valor}) == ("", "", "")


# --- Clasificacion de cookies (reporte, error 3; ronda 2) --------------------
@pytest.mark.parametrize("nombre", ["_ga", "_gid", "PHPSESSID", "cart_items",
                                    "zz_desconocida_9x7", "", "   "])
def test_clasificar_cookie_devuelve_siempre_tres_valores(nombre):
    r = backend.clasificar_cookie(nombre)
    assert isinstance(r, tuple) and len(r) == 3


def test_catalogo_propio_identifica_y_no_se_marca_deducido():
    cat, expl, base = backend.clasificar_cookie("_ga")
    assert base == "catalogo"
    assert base not in backend.BASES_DEDUCIDAS


def _un_comodin():
    for pref, _t, _d in backend.ODB_PREFIJOS:
        nombre = pref + "zzqq_inventado"
        if any(x in nombre for x in backend.SOSPECHOSAS):
            continue
        if any(nombre.startswith(p.lower()) for p, _t2, _d2 in backend.COOKIE_CATALOGO):
            continue
        if nombre in backend.ODB_EXACTAS:
            continue
        return nombre
    return None


def test_comodin_de_la_base_abierta_se_marca_como_deducido():
    """tp_x91 casaba con un comodin y salia como dato identificado."""
    nombre = _un_comodin()
    if not nombre:
        pytest.skip("no hay comodines cargados (falta la base abierta)")
    cat, expl, base = backend.clasificar_cookie(nombre)
    assert base == "odb-comodin"
    assert base in backend.BASES_DEDUCIDAS


def test_sugerencia_vetada_por_sesion_no_deja_base():
    for pref, tipo, _d in backend.ODB_PREFIJOS:
        if tipo != "esencial":
            nombre = pref + "_session_id"
            if any(x in nombre for x in backend.SOSPECHOSAS):
                cat, _e, base = backend.clasificar_cookie(nombre)
                assert (cat, base) == (None, "")
                return
    pytest.skip("ningun comodin no esencial con el que probar el veto")


def test_sin_sugerencia_la_explicacion_nunca_esta_vacia():
    cat, expl, base = backend.clasificar_cookie("cookie_que_no_conoce_nadie_9x7")
    assert (cat, base) == (None, "")
    assert isinstance(expl, str) and expl


# --- Marcas de tiempo (ronda 5) ---------------------------------------------
def test_hace_tiene_el_mismo_formato_que_now():
    """Las comparaciones entre marcas de tiempo son de texto: un formato
    distinto (sin microsegundos) las rompe por un pelo."""
    ahora, antes = backend.now(), backend.hace(horas=1)
    patron = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$"
    assert re.match(patron, ahora) and re.match(patron, antes)
    assert antes < ahora
