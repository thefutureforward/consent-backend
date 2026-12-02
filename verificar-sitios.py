# -*- coding: utf-8 -*-
"""Foto de todos los sitios de Optward, para comparar antes y despues de un
despliegue. Solo lee: no cambia nada en el servidor.

    py verificar-sitios.py foto     antes.json     (ANTES de fusionar a main)
    py verificar-sitios.py comparar antes.json     (DESPUES de que Railway despliegue)

Por defecto apunta a https://optward.com con el usuario admin. Se cambia con:
    OPTWARD_URL=https://otro.dominio  OPTWARD_USER=fulano  OPTWARD_PASS=...
Si no pones OPTWARD_PASS, la pide al empezar.

Que compara, sitio por sitio:
  - que el sitio siga existiendo, con el mismo nombre y dominios
  - que la clave publica sea la misma (si cambia, el codigo pegado en la web
    del cliente deja de guardar consentimientos)
  - que la configuracion guardada sea identica, campo por campo
  - que /api/config (lo que recibe el banner de cada visitante) responda 200
  - que la web del cliente siga teniendo el codigo instalado (aviso, no error:
    depende de la web del cliente, no de Optward)
Y ademas, que /consent-banner.js responda."""
import getpass
import hashlib
import json
import os
import ssl
import sys
import urllib.error
import urllib.request

BASE = os.environ.get("OPTWARD_URL", "https://optward.com").rstrip("/")
USUARIO = os.environ.get("OPTWARD_USER", "admin")
CTX = ssl.create_default_context()
try:
    import certifi                      # en Windows suele hacer falta
    CTX = ssl.create_default_context(cafile=certifi.where())
except Exception:
    pass

cookie = ""


def pide(ruta, cuerpo=None, absoluta=False, timeout=30):
    global cookie
    url = ruta if absoluta else BASE + ruta
    datos = json.dumps(cuerpo).encode() if cuerpo is not None else None
    req = urllib.request.Request(url, datos, method="POST" if datos else "GET")
    req.add_header("User-Agent", "optward-verificar-sitios/1")
    if datos:
        req.add_header("Content-Type", "application/json")
    if cookie and not absoluta:
        req.add_header("Cookie", cookie)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
            raw, st, hd = r.read(), r.status, r.headers
    except urllib.error.HTTPError as e:
        raw, st, hd = e.read(), e.code, e.headers
    sc = hd.get("Set-Cookie") if hd else None
    if sc and not absoluta:
        cookie = sc.split(";")[0]
    return st, raw


def jpide(ruta, cuerpo=None):
    st, raw = pide(ruta, cuerpo)
    try:
        return st, json.loads(raw)
    except Exception:
        return st, {}


def entrar():
    clave = os.environ.get("OPTWARD_PASS") or getpass.getpass("Contrasena de %s en %s: " % (USUARIO, BASE))
    st, d = jpide("/dash/login", {"username": USUARIO, "password": clave})
    if st != 200:
        sys.exit("No se pudo entrar (%s): %s" % (st, d.get("error", "")))


def foto():
    entrar()
    st, me = jpide("/dash/me")
    if st != 200:
        sys.exit("/dash/me devolvio %s" % st)
    sitios = {}
    for s in me.get("sites", []):
        sid = s["site_id"]
        st, d = jpide("/dash/site/get?site_id=" + sid)
        st_api, raw_api = pide("/api/config?site_id=" + sid)
        sitios[sid] = {
            "name": s.get("name"), "domain": s.get("domain") or "", "publicKey": s.get("publicKey"),
            "version": d.get("version"), "config": d.get("config") if st == 200 else None,
            "get_status": st, "api_config_status": st_api,
            "instalado": instalado(s.get("domain") or "", sid),
        }
        print("  %-28s %-14s config %s, api %s, en la web: %s" % (
            (s.get("name") or "")[:28], sid, st, st_api, sitios[sid]["instalado"]))
    st_js, raw_js = pide("/consent-banner.js")
    return {"base": BASE, "sitios": sitios, "banner_js": {
        "status": st_js, "bytes": len(raw_js), "sha256": hashlib.sha256(raw_js).hexdigest()[:16]}}


def instalado(dominios, sid):
    dom = dominios.split(",")[0].strip()
    if not dom or "localhost" in dom:
        return "sin dominio"
    url = dom if dom.startswith("http") else "https://" + dom
    try:
        st, raw = pide(url, absoluta=True, timeout=20)
    except Exception as e:
        return "no carga (%s)" % str(e)[:40]
    return "si" if sid.encode() in raw else ("no encontrado (HTTP %s)" % st)


def diferencias(a, b, ruta=""):
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            r = ruta + "." + k if ruta else k
            if k not in a:
                yield "%s: nuevo = %s" % (r, json.dumps(b[k], ensure_ascii=False)[:80])
            elif k not in b:
                yield "%s: DESAPARECIO (era %s)" % (r, json.dumps(a[k], ensure_ascii=False)[:80])
            else:
                yield from diferencias(a[k], b[k], r)
    elif a != b:
        yield "%s: %s -> %s" % (ruta or "(raiz)", json.dumps(a, ensure_ascii=False)[:60],
                                json.dumps(b, ensure_ascii=False)[:60])


def comparar(antes):
    ahora = foto()
    print("\n" + "=" * 60)
    errores, avisos = [], []
    for sid, a in antes["sitios"].items():
        b = ahora["sitios"].get(sid)
        nom = "%s (%s)" % (a.get("name"), sid)
        if not b:
            errores.append("%s: el sitio YA NO EXISTE" % nom); continue
        for campo in ("name", "domain", "publicKey"):
            if a[campo] != b[campo]:
                errores.append("%s: %s cambio: %s -> %s" % (nom, campo, a[campo], b[campo]))
        if b["get_status"] != 200:
            errores.append("%s: el panel no puede abrir su config (HTTP %s)" % (nom, b["get_status"]))
        elif a["config"] != b["config"]:
            difs = list(diferencias(a["config"], b["config"]))
            errores.append("%s: la configuracion CAMBIO:\n      " % nom + "\n      ".join(difs[:15]))
        if b["api_config_status"] != 200:
            errores.append("%s: /api/config devuelve %s: el banner de sus visitantes no carga"
                           % (nom, b["api_config_status"]))
        if a["instalado"] == "si" and b["instalado"] != "si":
            avisos.append("%s: antes el codigo estaba en su web y ahora: %s" % (nom, b["instalado"]))
    for sid in ahora["sitios"]:
        if sid not in antes["sitios"]:
            avisos.append("sitio nuevo desde la foto: %s (%s)" % (ahora["sitios"][sid]["name"], sid))
    js_a, js_b = antes["banner_js"], ahora["banner_js"]
    if js_b["status"] != 200:
        errores.append("/consent-banner.js devuelve %s" % js_b["status"])
    elif js_a["sha256"] != js_b["sha256"]:
        avisos.append("consent-banner.js cambio (%d -> %d bytes): es lo esperado si el release "
                      "trae cambios del banner" % (js_a["bytes"], js_b["bytes"]))

    for a in avisos:
        print("  AVISO  " + a)
    for e in errores:
        print("  ERROR  " + e)
    print("\n  %d sitios revisados: %d errores, %d avisos" % (len(antes["sitios"]), len(errores), len(avisos)))
    print("  TODO BIEN: ninguna configuracion se dano." if not errores else
          "  REVISA LOS ERRORES antes de dar el despliegue por bueno.")
    return 1 if errores else 0


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in ("foto", "comparar"):
        sys.exit(__doc__)
    modo, archivo = sys.argv[1], sys.argv[2]
    print("Optward en %s, usuario %s\n" % (BASE, USUARIO))
    if modo == "foto":
        f = foto()
        with open(archivo, "w", encoding="utf-8") as fh:
            json.dump(f, fh, ensure_ascii=False, indent=1)
        print("\n  Foto de %d sitios guardada en %s" % (len(f["sitios"]), archivo))
    else:
        with open(archivo, encoding="utf-8") as fh:
            sys.exit(comparar(json.load(fh)))
