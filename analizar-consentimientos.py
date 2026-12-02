# -*- coding: utf-8 -*-
"""Cuantos visitantes de un sitio aceptaron, rechazaron o personalizaron las
cookies, en porcentajes. Solo lee: no cambia nada en el servidor.

USO NORMAL (contra optward.com, sin tocar el servidor)

    py analizar-consentimientos.py "TFF Production"

    El sitio se busca por nombre (o parte del nombre) o por site_id.
    Muestra el total desde siempre y guarda una foto de los numeros en
    consentimientos-<site_id>.json. La siguiente vez que lo corras (por
    ejemplo manana a la misma hora) muestra ademas lo que paso ENTRE las dos
    fotos: asi salen los porcentajes de un dia.

    Por que fotos: el panel da los totales por tipo de decision pero no por
    fecha, asi que para saber "lo de ayer" hay que restar dos totales.

CON LA BASE DE DATOS (si tienes una copia de backend.db)

    py analizar-consentimientos.py "TFF Production" --db backend.db --horas 24

    Exacto por fecha y hora, con el detalle por dia y que categorias dejaron
    encendidas quienes personalizaron. Cuenta personas (consent_id) por su
    ultima decision, no clics.

SOLO DESDE UNA FECHA

    py analizar-consentimientos.py "TFF Production" --desde 2026-11-25

    Con lo que da el panel (las ultimas 25 decisiones con su hora). Si todo
    lo de esa fecha cabe ahi, sale exacto; si no, lo avisa.

Opciones: --horas N (por defecto 24, solo con --db), --dias N (igual que
--horas N*24). Servidor y usuario: OPTWARD_URL, OPTWARD_USER, OPTWARD_PASS.

Que significa cada decision:
  aceptaron      all, all-gpc  ("Aceptar todas"; all-gpc = acepto pero su
                               navegador manda GPC y la venta queda apagada)
  rechazaron     none          ("Rechazar")
  personalizaron custom        (guardo sus preferencias, o activo un
                               contenido bloqueado concreto, como un video)
  GPC            gpc           (no decidio la persona: su navegador pide no
                               rastrear y el banner rechazo por ella)
"Ignoraron" no se puede calcular todavia: el banner no avisa cuando se
muestra, solo cuando alguien decide."""
import argparse
import getpass
import json
import os
import sqlite3
import ssl
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

BASE = os.environ.get("OPTWARD_URL", "https://optward.com").rstrip("/")
USUARIO = os.environ.get("OPTWARD_USER", "admin")
CTX = ssl.create_default_context()
try:
    import certifi
    CTX = ssl.create_default_context(cafile=certifi.where())
except Exception:
    pass

GRUPOS = [("Aceptaron", ("all", "all-gpc")), ("Rechazaron", ("none",)),
          ("Personalizaron", ("custom",)), ("GPC (navegador)", ("gpc",))]
cookie = ""


# ---------------------------------------------------------------- servidor
def jpide(ruta, cuerpo=None):
    global cookie
    datos = json.dumps(cuerpo).encode() if cuerpo is not None else None
    req = urllib.request.Request(BASE + ruta, datos, method="POST" if datos else "GET")
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "optward-analizar/1")
    if cookie:
        req.add_header("Cookie", cookie)
    try:
        with urllib.request.urlopen(req, timeout=30, context=CTX) as r:
            raw, st, hd = r.read(), r.status, r.headers
    except urllib.error.HTTPError as e:
        raw, st, hd = e.read(), e.code, e.headers
    if hd and hd.get("Set-Cookie"):
        cookie = hd.get("Set-Cookie").split(";")[0]
    try:
        return st, json.loads(raw)
    except Exception:
        return st, {}


def buscar_sitio(texto):
    clave = os.environ.get("OPTWARD_PASS") or getpass.getpass("Contrasena de %s en %s: " % (USUARIO, BASE))
    st, d = jpide("/dash/login", {"username": USUARIO, "password": clave})
    if st != 200:
        sys.exit("No se pudo entrar (%s): %s" % (st, d.get("error", "")))
    st, me = jpide("/dash/me")
    sitios = me.get("sites", [])
    exacto = [s for s in sitios if s["site_id"] == texto or (s.get("name") or "").lower() == texto.lower()]
    parecidos = exacto or [s for s in sitios if texto.lower() in (s.get("name") or "").lower()]
    if len(parecidos) != 1:
        print("Sitios disponibles:")
        for s in sitios:
            print("  %-30s %s" % (s.get("name"), s["site_id"]))
        sys.exit("\n'%s' coincide con %d sitios. Usa el nombre completo o el site_id."
                 % (texto, len(parecidos)))
    return parecidos[0]


# ---------------------------------------------------------------- tablas
def agrupar(conteos):
    filas, usados = [], set()
    for nombre, claves in GRUPOS:
        filas.append((nombre, sum(conteos.get(k, 0) for k in claves)))
        usados.update(claves)
    otros = sum(n for k, n in conteos.items() if k not in usados)
    if otros:
        filas.append(("Otros (%s)" % ", ".join(sorted(k for k in conteos if k not in usados)), otros))
    return filas


def tabla(titulo, conteos):
    filas = agrupar(conteos)
    total = sum(n for _, n in filas)
    print("\n" + titulo)
    print("  " + "-" * 46)
    if not total:
        print("  Sin decisiones en este periodo.")
        return
    for nombre, n in filas:
        pct = 100.0 * n / total
        print("  %-26s %6d  %5.1f%%  %s" % (nombre, n, pct, "#" * int(round(pct / 4))))
    print("  " + "-" * 46)
    print("  %-26s %6d  100.0%%" % ("Total de decisiones", total))
    gente = total - dict(filas).get("GPC (navegador)", 0)
    if gente and gente != total:
        acept = dict(filas)["Aceptaron"]
        print("  Sin contar GPC (solo quien vio el banner y eligio): acepto el %.1f%%"
              % (100.0 * acept / gente))


def fmt_horas(h):
    return "%.1f horas" % h if h < 48 else "%.1f dias" % (h / 24)


# ---------------------------------------------------------------- modo fecha
def a_utc(fecha_local):
    """'2026-11-25' (medianoche en la hora de esta computadora) -> datetime UTC."""
    d = datetime.strptime(fecha_local, "%Y-%m-%d")
    return d.astimezone().astimezone(timezone.utc)


def modo_desde(sitio, fecha_local):
    """Filtra por fecha con lo que da el panel: los totales y las ULTIMAS 25
    decisiones con su hora. Si la mas vieja de esas 25 es anterior a la fecha
    pedida, todo lo de esa fecha en adelante esta dentro y el resultado es
    exacto. Si no, lo dice: faltarian decisiones que el panel no devuelve."""
    sid = sitio["site_id"]
    st, d = jpide("/dash/site/logs?site_id=" + sid)
    if st != 200:
        sys.exit("/dash/site/logs devolvio %s" % st)
    corte = a_utc(fecha_local)
    filas = d.get("rows") or []
    total = d.get("total") or 0

    def ts(f):
        return datetime.fromisoformat((f.get("ts") or "").replace("Z", "+00:00"))

    dentro = [f for f in filas if f.get("ts") and ts(f) >= corte]
    completo = len(filas) >= total or any(ts(f) < corte for f in filas if f.get("ts"))
    conteos = {}
    for f in dentro:
        conteos[f.get("choice") or "?"] = conteos.get(f.get("choice") or "?", 0) + 1
    tabla("DESDE EL %s (00:00, hora de esta computadora): %s (%s)"
          % (fecha_local, sitio.get("name"), sid), conteos)
    if dentro:
        primera = min(ts(f) for f in dentro).astimezone().strftime("%Y-%m-%d %H:%M")
        ultima = max(ts(f) for f in dentro).astimezone().strftime("%Y-%m-%d %H:%M")
        print("  Primera decision del periodo: %s   Ultima: %s" % (primera, ultima))
    if completo:
        print("\n  EXACTO: estan todas las decisiones desde esa fecha.")
    else:
        print("\n  INCOMPLETO: el panel solo devuelve las ultimas %d decisiones y todas son"
              % len(filas))
        print("  posteriores a esa fecha, asi que faltan las anteriores a %s."
              % min(ts(f) for f in filas).astimezone().strftime("%Y-%m-%d %H:%M"))
        print("  Usa una fecha mas reciente, o --db con una copia de backend.db.")

    por_dia = {}
    for f in dentro:
        dia = ts(f).astimezone().strftime("%Y-%m-%d")
        g = next((n for n, ks in GRUPOS if f.get("choice") in ks), "Otros")
        por_dia.setdefault(dia, {}).setdefault(g, 0)
        por_dia[dia][g] += 1
    if por_dia:
        print("\nPOR DIA")
        for dia in sorted(por_dia):
            tot = sum(por_dia[dia].values())
            partes = ", ".join("%s %d" % (n.split(" ")[0].lower(), por_dia[dia].get(n, 0))
                               for n, _ in GRUPOS if por_dia[dia].get(n))
            print("  %s  %3d decisiones  (%s)" % (dia, tot, partes))


# ---------------------------------------------------------------- modo fotos
def modo_fotos(sitio):
    sid = sitio["site_id"]
    st, d = jpide("/dash/site/logs?site_id=" + sid)
    if st != 200:
        sys.exit("/dash/site/logs devolvio %s" % st)
    ahora = datetime.now(timezone.utc)
    conteos = d.get("counts") or {}
    tabla("DESDE SIEMPRE: %s (%s)" % (sitio.get("name"), sid), conteos)

    archivo = "consentimientos-%s.json" % sid
    historia = []
    if os.path.exists(archivo):
        with open(archivo, encoding="utf-8") as f:
            historia = json.load(f)
    if historia:
        previa = historia[-1]
        t0 = datetime.fromisoformat(previa["ts"])
        horas = (ahora - t0).total_seconds() / 3600
        delta = {k: conteos.get(k, 0) - previa["counts"].get(k, 0)
                 for k in set(conteos) | set(previa["counts"])}
        delta = {k: v for k, v in delta.items() if v > 0}
        local0 = t0.astimezone().strftime("%Y-%m-%d %H:%M")
        tabla("DESDE LA FOTO ANTERIOR (%s, hace %s)" % (local0, fmt_horas(horas)), delta)
        if horas < 20:
            print("\n  Nota: pasaron menos de 20 horas desde la foto anterior. Para el")
            print("  porcentaje de un dia, corre el script a la misma hora manana.")
    else:
        print("\n  Primera foto de este sitio. Corre el mismo comando manana a esta")
        print("  hora y saldra lo que paso en esas 24 horas.")
    historia.append({"ts": ahora.isoformat(), "counts": conteos})
    with open(archivo, "w", encoding="utf-8") as f:
        json.dump(historia, f, indent=1)
    print("\n  Foto guardada en %s (%d fotos)." % (archivo, len(historia)))


# ---------------------------------------------------------------- modo base
def modo_db(sitio_txt, ruta_db, horas):
    if not os.path.exists(ruta_db):
        sys.exit("No existe %s" % ruta_db)
    c = sqlite3.connect("file:%s?mode=ro" % os.path.abspath(ruta_db).replace("\\", "/"), uri=True)
    c.row_factory = sqlite3.Row
    sitios = c.execute("SELECT site_id, name FROM sites").fetchall()
    s = [x for x in sitios if x["site_id"] == sitio_txt or sitio_txt.lower() in (x["name"] or "").lower()]
    if len(s) != 1:
        for x in sitios:
            print("  %-30s %s" % (x["name"], x["site_id"]))
        sys.exit("'%s' coincide con %d sitios." % (sitio_txt, len(s)))
    sid, nombre = s[0]["site_id"], s[0]["name"]
    desde = (datetime.now(timezone.utc) - timedelta(hours=horas)).strftime("%Y-%m-%dT%H:%M:%S")
    filas = c.execute("SELECT consent_id, choice, categories, ts FROM consent_logs "
                      "WHERE site_id=? AND ts>=? ORDER BY id", (sid, desde)).fetchall()
    # Una persona que cambia de opinion deja varias filas con el mismo
    # consent_id: cuenta su ULTIMA decision del periodo.
    ultima = {}
    for f in filas:
        ultima[f["consent_id"] or ("sin-id-%d" % len(ultima))] = f
    conteos = {}
    for f in ultima.values():
        conteos[f["choice"] or "?"] = conteos.get(f["choice"] or "?", 0) + 1
    tabla("ULTIMAS %s: %s (%s), %d personas (%d clics)"
          % (fmt_horas(horas), nombre, sid, len(ultima), len(filas)), conteos)

    por_dia = {}
    for f in ultima.values():
        dia = datetime.fromisoformat(f["ts"].replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d")
        g = next((n for n, ks in GRUPOS if f["choice"] in ks), "Otros")
        por_dia.setdefault(dia, {}).setdefault(g, 0)
        por_dia[dia][g] += 1
    if len(por_dia) > 1:
        print("\nPOR DIA (hora local)")
        cab = [n for n, _ in GRUPOS]
        print("  %-11s " % "dia" + " ".join("%14s" % n[:14] for n in cab) + "  total")
        for dia in sorted(por_dia):
            tot = sum(por_dia[dia].values())
            print("  %-11s " % dia + " ".join(
                "%8d %4.0f%%" % (por_dia[dia].get(n, 0), 100.0 * por_dia[dia].get(n, 0) / tot)
                for n in cab) + "  %5d" % tot)

    custom = [f for f in ultima.values() if f["choice"] == "custom"]
    if custom:
        encendidas = {}
        for f in custom:
            try:
                cats = json.loads(f["categories"] or "{}") or {}
            except Exception:
                cats = {}
            for k, v in cats.items():
                if v:
                    encendidas[k] = encendidas.get(k, 0) + 1
        print("\nQUIENES PERSONALIZARON (%d) dejaron encendida:" % len(custom))
        for k, n in sorted(encendidas.items(), key=lambda x: -x[1]):
            print("  %-20s %5d  %5.1f%%" % (k, n, 100.0 * n / len(custom)))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("sitio", help="nombre (o parte) o site_id")
    ap.add_argument("--db", help="ruta a una copia de backend.db")
    ap.add_argument("--horas", type=float, default=24)
    ap.add_argument("--dias", type=float)
    ap.add_argument("--desde", help="fecha AAAA-MM-DD: solo decisiones desde ese dia (hora local)")
    a = ap.parse_args()
    if a.db:
        if a.desde:
            a.horas = (datetime.now(timezone.utc) - a_utc(a.desde)).total_seconds() / 3600
        modo_db(a.sitio, a.db, a.dias * 24 if a.dias else a.horas)
    elif a.desde:
        print("Optward en %s, usuario %s" % (BASE, USUARIO))
        modo_desde(buscar_sitio(a.sitio), a.desde)
    else:
        print("Optward en %s, usuario %s" % (BASE, USUARIO))
        modo_fotos(buscar_sitio(a.sitio))
