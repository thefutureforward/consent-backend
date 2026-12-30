#!/usr/bin/env python3
"""
Backend multi-tenant (Fase 3). Esqueleto desplegable.

Decisiones tomadas por defecto (cambiables):
  - Stack: Python de la libreria estandar (corre con `py backend.py`, sin instalar nada).
  - Base de datos: SQLite (archivo backend.db). Migrable a Postgres al crecer.
  - Auth del dashboard: login propio con contrasena hasheada (pbkdf2) y cookie de sesion.

Que expone:
  Publico (para el banner en cualquier sitio, con CORS):
    GET  /api/config?site_id=...   -> la config de ese sitio (config remota)
    POST /api/consent              -> registra un consentimiento (append-only). Requiere X-Api-Key.
  Dashboard (requiere login):
    /dashboard                     -> panel web
    POST /dash/login | /dash/logout
    GET  /dash/me
    POST /dash/site/create
    GET  /dash/site/get?site_id=...
    POST /dash/site/save
    POST /dash/site/delete
    GET  /dash/site/logs?site_id=...

Ejecutar:  py backend.py     y abrir  http://localhost:8000/dashboard
Al primer arranque crea la base, un usuario demo y un sitio demo, e imprime las credenciales.

NOTA DE PRODUCCION: esto es un esqueleto. Para produccion hay que endurecer
(HTTPS, secretos fuera del codigo, rate limiting, y mover consent_logs a una
base con retencion y copias). El registro es append-only: solo se inserta.
"""
import json, os, re, sqlite3, uuid, hashlib, hmac, secrets, datetime, http.cookies, time, threading
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

# Configuracion por entorno (local funciona igual sin definir nada).
PORT = int(os.environ.get("PORT", 8000))                 # Railway inyecta PORT
HERE = os.path.dirname(os.path.abspath(__file__))
# La base va al volumen persistente si existe; si no, junto al codigo (local).
DATA_DIR = os.environ.get("DATA_DIR") or os.environ.get("RAILWAY_VOLUME_MOUNT_PATH") or HERE
DB = os.path.join(DATA_DIR, "backend.db")
# Cookie Secure cuando hay HTTPS delante (Railway lo termina en el borde).
SECURE_COOKIES = os.environ.get("SECURE_COOKIES", "1" if os.environ.get("RAILWAY_ENVIRONMENT") else "0") == "1"

# Config por defecto de un sitio nuevo (el diseno de marca actual).
DEFAULT_CONFIG = {
    "namespace": "fwc_consent",
    "consentVersion": "2025-01",
    "defaultLanguage": "en",
    "activeDeletion": True,
    "manageScripts": False,
    # Rechazar cuesta lo mismo que aceptar: misma caja, mismo tamano, misma
    # distancia del dedo. Un boton fantasma al lado de uno solido inclina la
    # eleccion aunque los dos textos sean correctos, y eso es justo lo que la
    # CPRA no admite. Va aqui, en la config del sitio NUEVO, y no en los
    # valores por defecto del bundle: cambiar aquello le movia el banner a
    # todos los clientes que ya estan en produccion sin que nadie lo pidiera.
    "buttons": {"equalWeight": True},
    # Enlace de exclusion de venta o cesion (CPRA). Apagado de serie: no todos
    # los clientes venden ni ceden datos, y poner el enlace en un sitio que no
    # lo hace confunde al visitante y no aporta nada. Se enciende marcando
    # primero que categorias venden, en Categorias.
    #
    # style "single" es el enlace unico del articulo 7015, titulado "Your
    # Privacy Choices", que EXIGE el icono oficial al lado. style "dual" son
    # los dos enlaces de los articulos 7013 y 7014, donde el icono no es
    # obligatorio. El icono se apunta con una URL: es una marca oficial con una
    # forma concreta y hay que servir ESE fichero, no uno parecido.
    "optOut": {"enabled": False, "style": "single", "icon": "", "href": "",
               "render": False},
    # Regimen por region. Por defecto opt-in para todo el mundo, que es el
    # estricto: el sitio que no lo configure pide permiso siempre, y eso nunca
    # es un incumplimiento. Las reglas se miran de la mas concreta a la menos
    # ("US-CA" antes que "US" antes que "EU").
    "regions": {"default": "optin", "rules": []},
    # Paleta "Expediente" (misma que styles/tokens.css del frontend).
    "colors": {"ink": "#16233B", "inkSoft": "#21344F", "accent": "#2F7E6C",
               "accentHover": "#2A7062", "accentSoft": "#DCEEE9", "accentPale": "#8FD3C2",
               "text": "#F5F0E6", "textBright": "#FBF8F1", "heading": "#16233B",
               "body": "#5A6673", "border": "#D3D8DE", "borderStrong": "#8A94A0",
               "switchOff": "#E7EAEE", "pillFg": "#3E6B54", "pillBg": "#E1EBE3",
               "cream": "#F5F0E6", "panelBg": "#FFFFFF"},
    "fonts": {"heading": "'IBM Plex Serif', Georgia, serif",
              "body": "'IBM Plex Sans', system-ui, -apple-system, 'Segoe UI', sans-serif",
              "mono": "'IBM Plex Mono', ui-monospace, SFMono-Regular, Menlo, monospace"},
    "webfont": True,
    # Prefijos de cookie que borra activeDeletion al denegar analitica.
    "cookiePatterns": ["_ga", "_gid", "_gat", "__utm", "_gcl"],
    # Reglas de bloqueo automatico por URL. El snippet de instalacion las
    # incrusta inline para que actuen antes de que el parser lance las etiquetas.
    "autoBlock": [],
    # Los dos idiomas, y el ingles primero porque es el idioma base. Antes solo
    # se sembraba "es": el banner en ingles no se rompia, porque cae a los
    # textos por defecto del bundle, pero un cliente que retocara su texto en
    # espanol se encontraba con que la version inglesa seguia diciendo lo
    # generico, sin un aviso de que faltaba la otra mitad.
    "texts": {"en": {"panelEyebrow": "Your control", "panelTitle": "Manage your cookies",
                     "panelIntro": "Essential cookies can't be turned off. Everything else is up to you.",
                     "rejectOptional": "Reject optional", "accept": "Accept all",
                     "save": "Save preferences"},
              "es": {"panelEyebrow": "Tu control", "panelTitle": "Gestiona tus cookies",
                     "panelIntro": "Las esenciales no se pueden desactivar. Lo demas lo decides tu.",
                     "rejectOptional": "Rechazar las opcionales", "accept": "Aceptar todas",
                     "save": "Guardar preferencias"}},
    "categories": [
        {"id": "esenciales", "locked": True,
         "label": {"es": "Esenciales", "en": "Essential"},
         "desc": {"es": "Mantienen tu sesion activa y recuerdan tu consentimiento.",
                  "en": "Keep your session active and remember your choice."},
         "signals": ["functionality_storage", "security_storage"]},
        {"id": "analitica", "locked": False,
         # NO "Analitica anonima". Lo decia asi hasta hoy, y el validador de
         # etiquetas que se acaba de anadir marca en rojo cualquier sitio nuevo
         # por culpa de este literal: cada cliente nacia con un error suyo.
         # Peor: el informe del bufete senalaba a EDG por llamar a su categoria
         # "Analitica anonima", y EDG lo saco de aqui. Google Analytics guarda
         # un identificador en una cookie de dos anos; no es anonima.
         "label": {"es": "Analitica", "en": "Analytics"},
         # "Sin perfiles publicitarios" si es cierto: esta categoria no
         # concede ninguna senal de publicidad. "Agregadas" no lo era.
         "desc": {"es": "Cuentan visitas y como se usa el sitio. Sin perfiles publicitarios.",
                  "en": "Count visits and how the site is used. No advertising profiles."},
         "signals": ["analytics_storage"]},
        {"id": "preferencias", "locked": False,
         "label": {"es": "Preferencias", "en": "Preferences"},
         "desc": {"es": "Recuerdan tu idioma y ajustes de interfaz.",
                  "en": "Remember your language and interface settings."},
         "signals": ["personalization_storage"]}
    ]
}

# ---------------------------------------------------------------- base de datos
# Registro publico. Apagado: las cuentas las crea un administrador.
REGISTRO_ABIERTO = os.environ.get("REGISTRO_ABIERTO") == "1"
# Dias que dura una sesion del panel antes de pedir login otra vez.
SESION_DIAS = int(os.environ.get("SESION_DIAS", "14"))
# Tope del cuerpo de una peticion. Lo mas grande que se manda es una config
# con CSS propio o un inventario de cookies: muy por debajo de esto.
MAX_CUERPO = 2 * 1024 * 1024
# Clave compartida con el worker del escaner. Sin ella, el endpoint que
# reparte trabajo queda cerrado: es la unica puerta del backend que no pasa
# por el login del panel.
SCANNER_KEY = os.environ.get("SCANNER_KEY", "")
# Un escaneo de ocho paginas por tres escenarios tarda unos minutos. Pasado
# este rato sin noticias, se da el worker por muerto y el trabajo vuelve a la
# cola, porque si no el sitio no se podria volver a escanear nunca.
MINUTOS_MUERTO = int(os.environ.get("SCAN_TIMEOUT_MIN", "20"))

def db():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    return c

def init_db():
    fresh = not os.path.exists(DB)
    c = db()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS sites(
      site_id TEXT PRIMARY KEY, name TEXT, domain TEXT, plan TEXT, created_at TEXT);
    CREATE TABLE IF NOT EXISTS api_keys(
      key TEXT PRIMARY KEY, site_id TEXT, kind TEXT, active INTEGER, created_at TEXT);
    CREATE TABLE IF NOT EXISTS site_config(
      site_id TEXT PRIMARY KEY, version INTEGER, json TEXT, updated_at TEXT);
    CREATE TABLE IF NOT EXISTS consent_logs(
      id INTEGER PRIMARY KEY AUTOINCREMENT, consent_id TEXT, site_id TEXT,
      choice TEXT, categories TEXT, version_texto TEXT, language TEXT,
      ts TEXT, ip TEXT, user_agent TEXT, gpc INTEGER DEFAULT 0);
    -- Registros de consentimiento que el servidor rechazo para un sitio que
    -- SI existe: clave publica que no casa o dominio no autorizado. Es casi
    -- siempre un codigo de instalacion mal pegado, y sin esto el cliente no se
    -- enteraba nunca: el visitante decide, el registro rebota y el panel
    -- seguia en verde. No se guarda IP ni nada del visitante, solo de donde
    -- venia la peticion.
    CREATE TABLE IF NOT EXISTS registros_rechazados(
      site_id TEXT, ts TEXT, motivo TEXT, origen TEXT);
    CREATE INDEX IF NOT EXISTS ix_rechazos ON registros_rechazados(site_id, ts);
    -- Origenes de rechazos que alguien del panel decidio ignorar (pruebas en
    -- local, previews de Vercel...). Solo esconden el aviso: los rechazos se
    -- siguen anotando, y "dejar de ignorar" los vuelve a mostrar.
    CREATE TABLE IF NOT EXISTS rechazos_ignorados(
      site_id TEXT, motivo TEXT, origen TEXT, quien TEXT, ts TEXT,
      PRIMARY KEY(site_id, motivo, origen));
    -- role:   super | admin | user      (super es el dueno de la instalacion)
    -- status: activo | pendiente        (el alta por registro nace pendiente)
    CREATE TABLE IF NOT EXISTS users(
      username TEXT PRIMARY KEY, pw_hash TEXT, salt TEXT, created_at TEXT,
      role TEXT DEFAULT 'user', status TEXT DEFAULT 'activo');
    CREATE TABLE IF NOT EXISTS sessions(
      token TEXT PRIMARY KEY, username TEXT, created_at TEXT);
    CREATE TABLE IF NOT EXISTS site_owners(
      username TEXT, site_id TEXT, PRIMARY KEY(username, site_id));
    -- Cookies observadas en el sitio real por el bundle. Una fila por nombre.
    -- status: nueva (sin clasificar) | asignada (ya tiene categoria) | ignorada
    CREATE TABLE IF NOT EXISTS cookies_found(
      site_id TEXT, name TEXT, first_seen TEXT, last_seen TEXT, hits INTEGER,
      sample_domain TEXT, phase TEXT, status TEXT, category TEXT, note TEXT,
      autor TEXT,
      PRIMARY KEY(site_id, name));
    -- Lo que una persona ya clasifico a mano, para no volver a preguntarlo en
    -- el siguiente sitio. Es lo unico que puede cubrir las cookies propias de
    -- cada empresa, que ningun catalogo publico va a traer nunca.
    -- Cola de escaneos. El backend solo apunta lo que hay que hacer: quien lo
    -- hace es el worker, que vive en otro servicio porque Chromium no cabe
    -- aqui (este backend es libreria estandar y sin dependencias a proposito).
    CREATE TABLE IF NOT EXISTS scan_jobs(
      id INTEGER PRIMARY KEY AUTOINCREMENT, site_id TEXT, url TEXT, paginas INTEGER,
      estado TEXT, pedido TEXT, tomado TEXT, terminado TEXT, resumen TEXT, quien TEXT,
      token TEXT);
    -- P6. Vigilancia continua. Lo que diferencia a P6 de pulsar el boton de
    -- escanear es esto: un reloj y una memoria. La memoria es scan_jobs.datos
    -- (la foto comparable de cada escaneo) y el reloj esta aqui.
    CREATE TABLE IF NOT EXISTS vigilancia(
      site_id TEXT PRIMARY KEY, activa INTEGER DEFAULT 0, dias INTEGER DEFAULT 7,
      url TEXT, paginas INTEGER DEFAULT 8, ultimo TEXT);
    -- Un aviso es un CAMBIO, nunca un estado. "Este sitio contacta 11
    -- terceros" no es un aviso, es el informe. "Hay uno que ayer no estaba y
    -- recibe identificadores" si lo es. Esa distincion es la unica razon por
    -- la que alguien sigue leyendo los avisos pasado un mes.
    CREATE TABLE IF NOT EXISTS avisos(
      id INTEGER PRIMARY KEY AUTOINCREMENT, site_id TEXT, job_id INTEGER,
      tipo TEXT, host TEXT, titulo TEXT, detalle TEXT, gravedad TEXT,
      cuando TEXT, visto INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS catalogo_aprendido(
      name TEXT, category TEXT, sitios INTEGER, primera TEXT, ultima TEXT,
      PRIMARY KEY(name, category));
    """)
    # Migracion para bases anteriores al rol. ALTER TABLE falla si la columna
    # ya existe, y no hay IF NOT EXISTS para columnas en SQLite.
    # Quien escribio cada cookie. Lo manda el escaner (P4) y es lo que permite
    # clasificar por procedencia cuando el nombre no dice nada.
    ck = [r[1] for r in c.execute("PRAGMA table_info(cookies_found)").fetchall()]
    if ck and "autor" not in ck:
        c.execute("ALTER TABLE cookies_found ADD COLUMN autor TEXT")
    # En que estados de consentimiento se vio el hallazgo. Lo manda el escaner y
    # es lo que permite decir "esto aparece ANTES de que nadie consienta", que
    # es la pregunta que hace cualquier auditoria externa.
    if ck and "fases" not in ck:
        c.execute("ALTER TABLE cookies_found ADD COLUMN fases TEXT")
    # HttpOnly la manda el escaner. Es la senal que distingue "la pone un
    # script" de "la pone el servidor en una cabecera", y en el segundo caso el
    # banner no puede hacer nada: hay que decirlo en vez de callarlo.
    if ck and "httponly" not in ck:
        c.execute("ALTER TABLE cookies_found ADD COLUMN httponly INTEGER")
    # Cuantas VISITAS distintas han visto esto, no cuantos avisos han llegado.
    # hits sube varias veces por visita (el inventario va por pasadas), asi que
    # no distingue "lo tienen todos" de "lo trajo un senor con una extension
    # rara". Para proponer el bloqueo de un dominio de un tercero esa
    # diferencia es la unica que importa. Lo marca el bundle con un booleano en
    # su sessionStorage: no se guarda identificador de nadie, ni aqui ni alli.
    if ck and "sesiones" not in ck:
        c.execute("ALTER TABLE cookies_found ADD COLUMN sesiones INTEGER DEFAULT 1")

    # De que region venia quien decidio, y bajo que regimen se le pregunto.
    # Sin esto, un registro de hace seis meses no puede defenderse: no dice si
    # a esa persona habia que pedirle permiso previo o bastaba con informarle.
    cl = [r[1] for r in c.execute("PRAGMA table_info(consent_logs)").fetchall()]
    if cl and "region" not in cl:
        c.execute("ALTER TABLE consent_logs ADD COLUMN region TEXT DEFAULT ''")
    if cl and "modo" not in cl:
        c.execute("ALTER TABLE consent_logs ADD COLUMN modo TEXT DEFAULT ''")
    # La ruta donde se le pregunto, sin query, y el hash del texto que vio.
    if cl and "pagina" not in cl:
        c.execute("ALTER TABLE consent_logs ADD COLUMN pagina TEXT DEFAULT ''")
    if cl and "texto_hash" not in cl:
        c.execute("ALTER TABLE consent_logs ADD COLUMN texto_hash TEXT DEFAULT ''")
    # De donde salio esa region. La cabecera la puede escribir cualquiera que
    # llegue directo al origen, asi que guardar "ES" a secas convierte una
    # afirmacion del visitante en un dato del registro legal. Aqui se anota la
    # cabecera que lo dijo y si habia un borde declarado que la respaldara:
    # "CF-IPCountry" cuando el operador lo configuro, "CF-IPCountry?" cuando no
    # hay forma de saber si venia del borde, y "" cuando nadie dijo nada.
    if cl and "region_fuente" not in cl:
        c.execute("ALTER TABLE consent_logs ADD COLUMN region_fuente TEXT DEFAULT ''")

    # El texto en si, UNA vez por hash y por sitio. Mil consentimientos con el
    # mismo banner son mil hashes y un texto. Sin esta tabla el hash del
    # registro no se puede resolver, y un registro que apunta a algo que ya no
    # existe no prueba nada.
    c.execute("""CREATE TABLE IF NOT EXISTS textos_consentimiento(
        site_id TEXT, hash TEXT, texto TEXT, primera_vez TEXT, veces INTEGER DEFAULT 0,
        PRIMARY KEY(site_id, hash))""")

    # Identifica a QUIEN se le entrego cada trabajo. Sin esto, un worker al que
    # se dio por muerto puede volver mas tarde y pisar el estado de un trabajo
    # que ya esta haciendo otro.
    sj = [r[1] for r in c.execute("PRAGMA table_info(scan_jobs)").fetchall()]
    if sj and "token" not in sj:
        c.execute("ALTER TABLE scan_jobs ADD COLUMN token TEXT")
    # El informe del escaneo, en markdown. Se guarda con el trabajo para que el
    # panel pueda enseñarlo: antes vivia solo en un fichero del disco de quien
    # lanzaba el escaner, y desde el panel no habia forma de verlo.
    if sj and "informe" not in sj:
        c.execute("ALTER TABLE scan_jobs ADD COLUMN informe TEXT")
    # La foto comparable del escaneo (P6). El informe en markdown no sirve para
    # comparar: cambia de redaccion con cualquier cosa. Esto es lo mismo
    # reducido a hosts, que recibio cada uno y cookies en frio.
    if sj and "datos" not in sj:
        c.execute("ALTER TABLE scan_jobs ADD COLUMN datos TEXT")

    cols = [r[1] for r in c.execute("PRAGMA table_info(users)").fetchall()]
    if "role" not in cols:
        c.execute("ALTER TABLE users ADD COLUMN role TEXT DEFAULT 'user'")
        # Quien ya existia era el unico que habia: se queda como admin para
        # no dejar la instalacion sin nadie que pueda gestionar usuarios.
        c.execute("UPDATE users SET role='admin'")
    # Migracion al rol super. Va atada a la columna status, que se anade una
    # sola vez: asi la promocion no se repite en cada arranque y un super al
    # que se degrade a proposito se queda degradado.
    if "status" not in cols:
        c.execute("ALTER TABLE users ADD COLUMN status TEXT DEFAULT 'activo'")
        c.execute("UPDATE users SET status='activo' WHERE status IS NULL")
        # Los administradores de antes pasan a super: eran los duenos de la
        # instalacion, y si no quedara ninguno nadie podria aprobar altas.
        c.execute("UPDATE users SET role='super' WHERE role='admin'")

    # Registros anteriores a GPC: la columna no existia.
    cols = [r[1] for r in c.execute("PRAGMA table_info(consent_logs)")]
    if "gpc" not in cols:
        c.execute("ALTER TABLE consent_logs ADD COLUMN gpc INTEGER DEFAULT 0")
    migra_cookies_found(c)
    c.commit()
    if fresh:
        seed(c)
    c.close()

# ---------------------------------------------------------------------------
# Catalogo de cookies conocidas. Sirve para SUGERIR una categoria cuando el
# bundle descubre una cookie nueva; la decision final siempre es del usuario.
# El orden importa: gana la primera coincidencia, asi que lo especifico va
# antes que lo generico ("_gat_" antes que "_ga").
# tipo: esencial | analitica | marketing | funcional
COOKIE_CATALOGO = [
    # --- Google Analytics / Ads / Tag Manager ---
    ("_gat",        "analitica", "Google Analytics: limita la frecuencia de peticiones."),
    ("_gid",        "analitica", "Google Analytics: identifica al visitante durante 24 h."),
    ("_ga",         "analitica", "Google Analytics: identifica al visitante (2 anos)."),
    ("__utm",       "analitica", "Google Analytics clasico (Urchin)."),
    ("_gcl",        "marketing", "Google Ads: atribucion de clics en campanas."),
    ("_gac",        "marketing", "Google Ads: datos de campana."),
    ("IDE",         "marketing", "DoubleClick de Google: publicidad y remarketing."),
    ("test_cookie", "marketing", "DoubleClick: comprueba si el navegador acepta cookies."),
    ("NID",         "marketing", "Google: preferencias y anuncios personalizados."),
    ("1P_JAR",      "marketing", "Google: estadisticas de uso de sus servicios."),
    ("SEARCH_SAMESITE", "esencial", "Google: control tecnico de envio de cookies."),
    # --- Registros de consentimiento (propios o de otro CMP) ---
    # Un registro de consentimiento esta exento: no se puede pedir permiso para
    # guardar el permiso. Pero si viene de OTRO banner instalado a la vez, hay
    # dos sistemas decidiendo y conviene retirar el viejo.
    ("accepted_tracking",   "esencial", "Registro de consentimiento del propio sitio."),
    ("accepted_cookies",    "esencial", "Registro de consentimiento del propio sitio."),
    ("cookie_consent",      "esencial", "Registro de consentimiento del propio sitio."),
    ("cookieconsent_status","esencial", "Cookie Consent (Osano): otro banner instalado."),
    ("CookieConsent",       "esencial", "Cookiebot: otro banner instalado."),
    ("cookielawinfo",       "esencial", "CookieYes / GDPR Cookie Consent: otro banner instalado."),
    ("OptanonConsent",      "esencial", "OneTrust: otro banner instalado."),
    ("OptanonAlertBoxClosed","esencial","OneTrust: otro banner instalado."),
    ("euconsent-v2",        "esencial", "TCF de IAB: registro de consentimiento publicitario."),
    ("_iub_cs",             "esencial", "Iubenda: otro banner instalado."),
    ("borlabs-cookie",      "esencial", "Borlabs (WordPress): otro banner instalado."),
    ("moove_gdpr_popup",    "esencial", "GDPR Cookie Compliance (WordPress): otro banner instalado."),
    ("complianz",           "esencial", "Complianz (WordPress): otro banner instalado."),
    # --- WhatConverts ---
    # Seguimiento de llamadas y formularios: cambia el telefono que se ve en la
    # pagina segun de donde venga la visita, y ata esa llamada a la campana.
    # Es marketing con todas las letras, aunque el cliente lo tenga en la
    # cabeza como "analitica de leads".
    ("wc_sid",       "marketing", "WhatConverts: ata la visita a la llamada o el formulario."),
    ("wcsid",        "marketing", "WhatConverts: identificador de sesion del seguimiento."),
    ("_wc_visitor",  "marketing", "WhatConverts: identifica al visitante entre sesiones."),
    ("wc_visitor",   "marketing", "WhatConverts: identifica al visitante entre sesiones."),
    ("wc_lead",      "marketing", "WhatConverts: marca la visita que acabo en contacto."),
    # --- LeadLander / Trackalyzer ---
    ("trackalyzer",  "analitica", "LeadLander: identifica visitantes y sigue su recorrido."),
    ("llvisit",      "analitica", "LeadLander: control de la visita actual."),
    # --- HubSpot ---
    ("hubspotutk",  "marketing", "HubSpot: identifica al visitante entre sesiones."),
    ("__hstc",      "marketing", "HubSpot: seguimiento principal del visitante."),
    ("__hssrc",     "esencial",  "HubSpot: detecta si es una sesion nueva."),
    ("__hssc",      "analitica", "HubSpot: control de sesion para analitica."),
    ("__hs_opt_out","esencial",  "HubSpot: recuerda el rechazo del propio banner de HubSpot."),
    ("__hs_do_not_track", "esencial", "HubSpot: recuerda la peticion de no seguimiento."),
    ("messagesUtk", "marketing", "HubSpot: identifica al usuario del chat."),
    # --- Meta / redes ---
    ("_fbp",        "marketing", "Meta (Facebook) Pixel: publicidad y medicion."),
    ("fr",          "marketing", "Meta: publicidad y remarketing."),
    ("_ttp",        "marketing", "TikTok Pixel: medicion de campanas."),
    ("li_",         "marketing", "LinkedIn: seguimiento e insight tag."),
    ("_pin_",       "marketing", "Pinterest: medicion de conversiones."),
    # --- Analitica de terceros ---
    ("_hj",         "analitica", "Hotjar: mapas de calor y grabacion de sesion."),
    ("_clck",       "analitica", "Microsoft Clarity: identificador de analitica."),
    ("_clsk",       "analitica", "Microsoft Clarity: une las visitas de una sesion."),
    ("MUID",        "marketing", "Microsoft: identificador publicitario."),
    ("_uetsid",     "marketing", "Microsoft Ads UET: seguimiento de conversiones."),
    ("_uetvid",     "marketing", "Microsoft Ads UET: identificador persistente."),
    ("mp_",         "analitica", "Mixpanel: analitica de producto."),
    ("amplitude",   "analitica", "Amplitude: analitica de producto."),
    ("ajs_",        "analitica", "Segment: analitica."),
    ("_pk_",        "analitica", "Matomo: analitica."),
    # --- Video / contenido embebido ---
    ("vuid",        "analitica", "Vimeo: identificador de analitica del reproductor."),
    ("player",      "funcional", "Vimeo: preferencias del reproductor."),
    ("VISITOR_INFO1_LIVE", "marketing", "YouTube: estima el ancho de banda y personaliza."),
    ("YSC",         "marketing", "YouTube: seguimiento de videos vistos."),
    ("PREF",        "funcional", "YouTube/Google: preferencias del reproductor."),
    # --- El propio banner ---
    # Guarda la decision del visitante. Es esencial por definicion y ademas el
    # bundle la protege de su propio borrado: sin ella volveria a preguntar.
    ("fwc_consent",  "esencial", "Este banner: guarda la decision del visitante."),
    ("cookie_consent", "esencial", "Banner de consentimiento: guarda la decision."),
    # --- Infraestructura y sesion (esenciales) ---
    ("PHPSESSID",   "esencial", "PHP: identificador de sesion del servidor."),
    ("JSESSIONID",  "esencial", "Java: identificador de sesion del servidor."),
    ("ASP.NET_SessionId", "esencial", "ASP.NET: identificador de sesion."),
    ("__cf_bm",     "esencial", "Cloudflare: distingue humanos de bots."),
    ("cf_clearance","esencial", "Cloudflare: recuerda que se supero la verificacion."),
    ("__cfduid",    "esencial", "Cloudflare: identificacion de seguridad (obsoleta)."),
    ("csrftoken",   "esencial", "Proteccion contra falsificacion de peticiones."),
    ("XSRF-TOKEN",  "esencial", "Proteccion contra falsificacion de peticiones."),
    ("wordpress_logged_in", "esencial", "WordPress: sesion iniciada."),
    ("wp-settings", "funcional", "WordPress: preferencias del escritorio."),
    ("woocommerce_cart_hash", "esencial", "WooCommerce: contenido del carrito."),
    ("wp_woocommerce_session", "esencial", "WooCommerce: sesion de compra."),
    ("PrestaShop",  "esencial", "PrestaShop: sesion de la tienda."),
    ("laravel_session", "esencial", "Laravel: sesion del servidor."),
    ("modx",        "esencial", "MODX: sesion del gestor de contenidos."),
    ("SERVERID",    "esencial", "Balanceador de carga: mantiene el servidor asignado."),
    ("AWSALB",      "esencial", "AWS: balanceo de carga."),
    ("__stripe",    "esencial", "Stripe: prevencion de fraude en el pago."),
    ("__Secure-",   "esencial", "Cookie de seguridad del navegador."),
    ("__Host-",     "esencial", "Cookie de seguridad del navegador."),
]


def cookie_propia(c, site_id):
    """Nombre de la cookie donde el banner guarda la decision, segun el
    namespace configurado. Se calcula igual que en el bundle (core.js)."""
    fila = c.execute("SELECT json FROM site_config WHERE site_id=?", (site_id,)).fetchone()
    if not fila:
        return ""
    try:
        return (json.loads(fila["json"]).get("namespace") or "") + "_cookie_consent"
    except Exception:
        return ""



# Quien pone cada cookie. Es lo que de verdad importa en un cookie audit: las
# cookies de un dominio ajeno no se pueden leer desde JavaScript (el navegador
# no lo permite), pero la mayoria de lo que se llama "de terceros" son cookies
# del dominio propio escritas por un proveedor externo. Eso si se sabe por el
# nombre, y es lo que hay que declarar.
PROVEEDORES = [
    ("_ga",         "Google Analytics",    "google-analytics.com"),
    ("_gid",        "Google Analytics",    "google-analytics.com"),
    ("_gat",        "Google Analytics",    "google-analytics.com"),
    ("__utm",       "Google Analytics",    "google-analytics.com"),
    ("_gcl",        "Google Ads",          "google.com"),
    ("_gac",        "Google Ads",          "google.com"),
    ("IDE",         "Google Ads",          "doubleclick.net"),
    ("test_cookie", "Google Ads",          "doubleclick.net"),
    ("NID",         "Google",              "google.com"),
    ("1P_JAR",      "Google",              "google.com"),
    ("__hstc",      "HubSpot",             "hubspot.com"),
    ("__hssc",      "HubSpot",             "hubspot.com"),
    ("__hssrc",     "HubSpot",             "hubspot.com"),
    ("hubspotutk",  "HubSpot",             "hubspot.com"),
    ("__hs_",       "HubSpot",             "hubspot.com"),
    ("_fbp",        "Meta (Facebook)",     "facebook.com"),
    ("_fbc",        "Meta (Facebook)",     "facebook.com"),
    ("fr",          "Meta (Facebook)",     "facebook.com"),
    ("_hj",         "Hotjar",              "hotjar.com"),
    ("_clck",       "Microsoft Clarity",   "clarity.ms"),
    ("_clsk",       "Microsoft Clarity",   "clarity.ms"),
    ("MUID",        "Microsoft",           "bing.com"),
    ("_uetsid",     "Microsoft Ads",       "bing.com"),
    ("_uetvid",     "Microsoft Ads",       "bing.com"),
    ("li_",         "LinkedIn",            "linkedin.com"),
    ("bcookie",     "LinkedIn",            "linkedin.com"),
    ("bscookie",    "LinkedIn",            "linkedin.com"),
    ("lidc",        "LinkedIn",            "linkedin.com"),
    ("UserMatchHistory", "LinkedIn",       "linkedin.com"),
    ("_ttp",        "TikTok",              "tiktok.com"),
    ("_tt_",        "TikTok",              "tiktok.com"),
    ("_pin_",       "Pinterest",           "pinterest.com"),
    ("_scid",       "Snapchat",            "snapchat.com"),
    ("personalization_id", "X (Twitter)",  "twitter.com"),
    ("muc_ad",      "X (Twitter)",         "twitter.com"),
    ("vuid",        "Vimeo",               "vimeo.com"),
    ("player",      "Vimeo",               "vimeo.com"),
    ("VISITOR_INFO1_LIVE", "YouTube",      "youtube.com"),
    ("YSC",         "YouTube",             "youtube.com"),
    ("__cf_bm",     "Cloudflare",          "cloudflare.com"),
    ("cf_",         "Cloudflare",          "cloudflare.com"),
    ("__stripe",    "Stripe",              "stripe.com"),
    ("intercom-",   "Intercom",            "intercom.io"),
    ("_mkto_trk",   "Marketo",             "marketo.com"),
    ("__insp",      "Inspectlet",          "inspectlet.com"),
    ("ajs_",        "Segment",             "segment.com"),
    ("amplitude",   "Amplitude",           "amplitude.com"),
    ("mp_",         "Mixpanel",            "mixpanel.com"),
    ("trackalyzer", "LeadLander",          "leadlander.com"),
    ("wc_",         "WhatConverts",        "whatconverts.com"),
    ("wcsid",       "WhatConverts",        "whatconverts.com"),
    ("_mcid",       "Mailchimp",           "mailchimp.com"),
    ("mailchimp",   "Mailchimp",           "mailchimp.com"),
]



# Claves de extensiones del navegador. El bundle nuevo ya no las manda, pero
# un sitio con el bundle viejo si, y una fila sucia en la base se queda para
# siempre. Doble puerta, a proposito.
EXTENSIONES_NAVEGADOR = (
    "__darkreader__", "walletlink", "eip6963", "__coupert", "__ext_app_",
    "microsoftapplicationstelemetry", "rc_mfe_", "__cb_resourcesearch",
    "_bettercampus", "__metamask", "__phantom", "grammarly", "__honey",
    "__react_devtools", "__vue_devtools", "loom-", "__pocket", "adblock",
)

# ---- Region del visitante ---------------------------------------------------
# El pais y la region los pone el borde (Railway, Cloudflare, Vercel,
# CloudFront), no el navegador: el navegador no sabe donde esta y lo que diga
# seria falsificable. Cada proveedor usa su propia cabecera, asi que se miran
# todas las conocidas en orden.
#
# Estas cabeceras SOLO valen si hay un borde delante que las ponga. Si alguien
# llega directo al origen puede escribirlas a mano, asi que lo que decidan no
# puede ser una puerta de seguridad: aqui deciden que banner se ensena, no a
# que datos se accede. Un visitante que se invente la cabecera se auto-aplica
# un regimen mas estricto o mas laxo A SI MISMO, y nada mas.
CAB_PAIS = ("CF-IPCountry", "X-Vercel-IP-Country", "CloudFront-Viewer-Country",
            "X-Country-Code", "X-Geo-Country", "Fastly-Geo-Country")
CAB_REGION = ("CF-Region-Code", "X-Vercel-IP-Country-Region",
              "CloudFront-Viewer-Country-Region", "X-Geo-Region")

# Que borde hay delante. Las cabeceras de pais solo valen si las pone un borde
# (Cloudflare, Vercel...) que ademas pisa la que mande el visitante; si la
# peticion llega directa al origen, la cabecera la escribe quien quiera.
# Railway no tiene borde delante, y ahi un `curl -H "CF-IPCountry: ES"`
# devolvia country: ES y quedaba guardado como prueba en el registro.
#
# CONSENT_BORDE dice cual hay:
#   (sin definir) | ninguno  no se lee NINGUNA cabecera de pais. Las reglas por
#                            region no se aplican y todo el mundo recibe el modo
#                            estricto, que es el que nunca incumple. Es lo
#                            correcto en Railway.
#   cloudflare | vercel | cloudfront | fastly
#                            solo las cabeceras de ese proveedor, y lo leido
#                            queda verificado en el registro.
#   todas                    las seis, marcadas como no verificadas. Era el
#                            comportamiento por defecto hasta la ronda 5; queda
#                            solo para quien lo pida a proposito.
# Un valor desconocido cuenta como "ninguno": si el nombre del borde esta mal
# escrito, lo seguro es no fiarse de nada, no fiarse de todo.
BORDES = {
    "cloudflare": (("CF-IPCountry",), ("CF-Region-Code",)),
    "vercel":     (("X-Vercel-IP-Country",), ("X-Vercel-IP-Country-Region",)),
    "cloudfront": (("CloudFront-Viewer-Country",), ("CloudFront-Viewer-Country-Region",)),
    "fastly":     (("Fastly-Geo-Country",), ("X-Geo-Region",)),
}


_BORDE_AVISADO = set()


def _borde():
    """(cabeceras_pais, cabeceras_region, declarado). declarado es el nombre
    del proveedor, "todas" o "" cuando no se lee ninguna."""
    v = (os.environ.get("CONSENT_BORDE") or "").strip().lower()
    if v in BORDES:
        return BORDES[v][0], BORDES[v][1], v
    if v == "todas":
        return CAB_PAIS, CAB_REGION, "todas"
    if v and v not in ("ninguno", "none", "off") and v not in _BORDE_AVISADO:
        # Una vez por proceso: esto corre en cada peticion.
        _BORDE_AVISADO.add(v)
        print("[region] CONSENT_BORDE=%r no es un borde conocido (%s, todas, "
              "ninguno): no se lee ninguna cabecera de pais."
              % (v, ", ".join(sorted(BORDES))))
    return (), (), ""


def estado_borde():
    """Para el panel: que borde hay declarado. "" = ninguno."""
    return _borde()[2]

# Paises del Espacio Economico Europeo mas Reino Unido y Suiza: donde el
# consentimiento tiene que ser previo y explicito.
EEE = {"AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR", "DE", "GR",
       "HU", "IE", "IT", "LV", "LI", "LT", "LU", "MT", "NL", "NO", "PL", "PT",
       "RO", "SK", "SI", "ES", "SE", "IS", "GB", "CH"}


def procedencia(headers):
    """(pais, region, fuente). fuente es la cabecera que dijo el pais, con "?"
    detras cuando se leyo sin un borde que la respalde (CONSENT_BORDE=todas),
    y "" si nadie dijo nada o no se lee ninguna (el caso por defecto). Es lo que distingue un dato del borde de una afirmacion del propio
    visitante, y por eso se guarda con el registro en vez de tirarse aqui."""
    cab_pais, cab_region, declarado = _borde()
    pais = region = fuente = ""
    for k in cab_pais:
        v = (headers.get(k) or "").strip().upper()
        # Cloudflare manda XX cuando no lo sabe, y T1 para trafico de Tor.
        if v and v not in ("XX", "T1"):
            pais = v[:2]
            # Con "todas" no hay un borde que la respalde: queda marcada.
            fuente = (k + "?") if declarado == "todas" else k
            break
    for k in cab_region:
        v = (headers.get(k) or "").strip().upper()
        if v:
            region = v[:8]
            break
    return pais, region, fuente


# Lo que puede mandar el bundle en "choice". "all-gpc" es aceptar todo con la
# senal GPC encendida (se aceptan todas menos la venta de datos).
# "accept" y "reject" son de versiones antiguas del banner (y del smoke test):
# se siguen aceptando por si queda alguna copia servida desde otro sitio.
DECISIONES_VALIDAS = ("all", "all-gpc", "none", "custom", "gpc", "accept", "reject")


def valida_registro(data):
    """(campos limpios, motivo del fallo). Sin fallo, motivo = ""."""
    choice = data.get("choice")
    if choice not in DECISIONES_VALIDAS:
        return {}, "decision desconocida"
    cats = data.get("categories")
    if isinstance(cats, list):
        # Formato antiguo: la lista de categorias aceptadas.
        if len(cats) > 40 or not all(isinstance(k, str) and 0 < len(k) <= 64 and k.isprintable()
                                     for k in cats):
            return {}, "categorias con formato incorrecto"
    elif cats is not None:
        if not isinstance(cats, dict) or len(cats) > 40:
            return {}, "categorias con formato incorrecto"
        limpias = {}
        for k, v in cats.items():
            # Cualquier id que el cliente haya puesto a su categoria (con tildes
            # incluidas): lo que se corta es lo absurdo, no lo distinto.
            if not isinstance(k, str) or not (0 < len(k) <= 64) or not k.isprintable():
                return {}, "categoria con nombre incorrecto"
            if isinstance(v, bool):
                limpias[k] = v
            elif v in (0, 1):
                limpias[k] = bool(v)
            else:
                return {}, "categoria con valor que no es si/no"
        cats = limpias
    cid = data.get("consent_id")
    if cid is not None and (not isinstance(cid, str) or len(cid) > 64):
        return {}, "consent_id incorrecto"
    fuera = {"categories": cats}
    for campo, tope in (("version", 64), ("language", 16)):
        v = data.get(campo)
        fuera[campo] = str(v)[:tope] if v is not None else None
    return fuera, ""


TOPE_RECHAZOS_HORA = 200


def hace(horas=0, dias=0):
    """Un instante pasado con el MISMO formato que now(), para que las
    comparaciones de texto entre marcas de tiempo valgan."""
    t = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=horas, days=dias)
    return t.isoformat().replace("+00:00", "Z")


# Origenes que nunca son un visitante real: el equipo probando en su maquina.
# Antes llenaban el aviso rojo del panel ("se estan perdiendo pruebas") con
# rechazos de 127.0.0.1 que no se pueden arreglar ni quitar.
ORIGENES_LOCALES = ("localhost", "127.0.0.1", "::1", "0.0.0.0", "[::1]")


def es_origen_local(origen):
    o = (origen or "").strip().lower()
    return o in ORIGENES_LOCALES or o.endswith(".localhost") or o.endswith(".local")


def anota_rechazo(c, site_id, motivo, origen):
    """Guarda un registro rechazado de un sitio que existe. Con tope por hora:
    la clave publica viaja en el HTML de todos los clientes, asi que
    cualquiera puede mandar peticiones malas a mano, y sin tope esta tabla la
    llenaria quien quisiera."""
    try:
        if not site_id or not c.execute("SELECT 1 FROM sites WHERE site_id=?",
                                        (site_id,)).fetchone():
            return
        if es_origen_local(origen):
            return
        hace_hora = hace(horas=1)
        n = c.execute("SELECT COUNT(*) FROM registros_rechazados WHERE site_id=? AND ts>=?",
                      (site_id, hace_hora)).fetchone()[0]
        if n >= TOPE_RECHAZOS_HORA:
            return
        c.execute("INSERT INTO registros_rechazados(site_id,ts,motivo,origen) VALUES(?,?,?,?)",
                  (site_id, now(), motivo, (origen or "")[:120]))
        c.commit()
    except Exception as e:
        print("[rechazos] no se pudo anotar: %s" % e)


# Origenes que no son una instalacion del cliente sino una copia de paso de
# su pagina: traductores, caches y archivos. Ahi el banner funciona igual pero
# no hay nada que autorizar.
ORIGENES_DE_PASO = ("translate.goog", "translate.googleusercontent.com",
                    "webcache.googleusercontent.com", "googleusercontent.com",
                    "translatoruser-int.com", "microsofttranslator.com",
                    "web.archive.org", "archive.org", "archive.ph", "archive.today",
                    "bingj.com", "yandex.net")
# Sufijos de dos niveles (co.uk, com.mx...) para sacar el "nombre" de un dominio.
_SEGUNDO_NIVEL = ("com", "co", "org", "net", "gob", "gov", "edu", "ac", "or", "ne")


def nombre_de_dominio(host):
    """'tienda.ejemplo.com.mx' -> 'ejemplo'. Aproximado, pero basta para ver
    que ejemplo.net o staging.ejemplo.io son del mismo dueno que ejemplo.com."""
    partes = [x for x in (host or "").lower().split(".") if x]
    if len(partes) < 2:
        return host or ""
    if len(partes) >= 3 and len(partes[-1]) == 2 and partes[-2] in _SEGUNDO_NIVEL:
        return partes[-3]
    return partes[-2]


def _columna_host_avisos(c):
    """La columna host llego despues que la tabla: se anade si falta."""
    cols = [r[1] for r in c.execute("PRAGMA table_info(avisos_instalacion)")]
    if cols and "host" not in cols:
        c.execute("ALTER TABLE avisos_instalacion ADD COLUMN host TEXT")


def tipo_de_rechazo(motivo, origen, dominios):
    """Que es cada grupo de rechazos, para que el panel diga que hacer:
    tuyo        -> parece del cliente (mismo nombre, otra extension o
                   subdominio de otra extension): autorizarlo.
    de_paso     -> traductor, cache o archivo: no hay nada que hacer.
    ajeno       -> otra web con el codigo copiado: ignorar.
    clave       -> el codigo pegado lleva una clave que ya no es la del sitio.
    formato     -> la peticion no tenia forma de registro: no la mando el banner."""
    if motivo in ("clave", "formato"):
        return motivo
    o = (origen or "").lower()
    if any(o == x or o.endswith("." + x) for x in ORIGENES_DE_PASO):
        return "de_paso"
    nombres = {nombre_de_dominio(d.strip()) for d in (dominios or "").split(",") if d.strip()}
    if o and nombre_de_dominio(o) in nombres:
        return "tuyo"
    return "ajeno"


def resumen_rechazos(c, site_id, dias=7):
    """Lo que ve el panel: los rechazos de los ultimos dias, agrupados.

    El total es el de TODOS los grupos, no solo de los que se listan: antes se
    sumaban solo los 5 primeros y el aviso decia 22 donde habia 50. Los grupos
    de un dominio que ya se autorizo despues no cuentan: ese problema ya esta
    resuelto aunque sus rechazos sigan dentro de la ventana."""
    desde = hace(dias=dias)
    fila = c.execute("SELECT domain FROM sites WHERE site_id=?", (site_id,)).fetchone()
    dominios = (fila["domain"] if fila else "") or ""
    ign = {(f["motivo"], f["origen"]) for f in c.execute(
        "SELECT motivo, origen FROM rechazos_ignorados WHERE site_id=?", (site_id,))}
    filas = [dict(f) for f in c.execute(
        "SELECT motivo, origen, COUNT(*) AS n, MAX(ts) AS ultimo FROM registros_rechazados "
        "WHERE site_id=? AND ts>=? GROUP BY motivo, origen ORDER BY ultimo DESC",
        (site_id, desde)).fetchall()]
    # Los locales que ya estaban anotados de antes de este cambio tampoco cuentan.
    filas = [f for f in filas if not es_origen_local(f["origen"])]
    filas = [f for f in filas if not (f["motivo"] == "dominio" and f["origen"]
                                      and origen_permitido(f["origen"], "", dominios))]
    vistas = [f for f in filas if (f["motivo"], f["origen"] or "") not in ign]
    for f in vistas:
        f["tipo"] = tipo_de_rechazo(f["motivo"], f["origen"], dominios)
    # Primero lo que el cliente puede arreglar, luego lo demas; dentro, lo mas
    # reciente arriba.
    orden = {"clave": 0, "tuyo": 1, "formato": 2, "ajeno": 3, "de_paso": 4}
    vistas.sort(key=lambda f: f["ultimo"], reverse=True)
    vistas.sort(key=lambda f: orden.get(f["tipo"], 9))
    TOPE = 10
    return {"dias": dias, "total": sum(f["n"] for f in vistas), "grupos": vistas[:TOPE],
            "mas": max(0, len(vistas) - TOPE),
            "accionables": sum(f["n"] for f in vistas if f["tipo"] in ("clave", "tuyo")),
            "ignorados": [{"motivo": m, "origen": o} for (m, o) in sorted(ign)]}


def region_de(headers):
    """(pais, region) en mayusculas, o ("", "") si no hay borde que lo diga."""
    pais, region, _ = procedencia(headers)
    return pais, region


# Claves que nunca viajan en una config, ni al guardarla ni al servirla.
# JSON.parse las crea como propiedad propia, y cualquier mezcla profunda que
# haga el navegador acaba escribiendo dentro de Object.prototype: con
# {"__proto__": {"locked": true}} guardado desde el panel, toda categoria
# heredaba locked y se concedia todo. El bundle tiene su propia guarda; esta
# es la segunda puerta, y ademas protege al JS del propio panel, que tambien
# parsea esta config.
VETADAS_JSON = ("__proto__", "constructor", "prototype")


# cookiePatterns escritos como texto suelto ("_gcl") los trata el bundle como
# Analytics: se borran solo si se deniega la analitica. Asi, quien aceptaba
# SOLO Analytics se quedaba con las cookies de Google Ads (_gcl_au) y de Meta.
# Se arregla al SERVIR la config, sin tocar el bundle ni lo guardado: los
# prefijos conocidos se mandan ya como {match, category} con la categoria del
# sitio que lleva la senal correcta. Lo desconocido se deja como estaba.
PREFIJOS_PUBLICIDAD = ("_gcl", "_fbp", "_fbc", "_uet", "_ttp", "_pin_unauth",
                       "_scid", "_rdt_uuid", "li_fat_id")
PREFIJOS_ANALITICA = ("_ga", "_gid", "_gat", "__utm", "_hj", "_clck", "_clsk", "_pk_")
# Lo mismo que trae el bundle cuando la config no dice nada.
PATRONES_POR_DEFECTO = ["_ga", "_gid", "_gat", "__utm", "_gcl"]


def _categoria_con_senal(cats, senal):
    for c in cats:
        if isinstance(c, dict) and c.get("id") and not c.get("locked") and \
                isinstance(c.get("signals"), list) and senal in c["signals"]:
            return c["id"]
    return None


def normaliza_patrones(cfg):
    cats = cfg.get("categories")
    if not isinstance(cats, list) or not cats:
        return cfg              # sin categorias propias no hay a que asignar
    pats = cfg.get("cookiePatterns")
    if not isinstance(pats, list) or not pats:
        pats = list(PATRONES_POR_DEFECTO)
    pub = _categoria_con_senal(cats, "ad_storage")
    ana = _categoria_con_senal(cats, "analytics_storage")
    out = []
    for p in pats:
        if isinstance(p, str):
            if pub and p.startswith(PREFIJOS_PUBLICIDAD):
                out.append({"match": p, "category": pub}); continue
            if ana and p.startswith(PREFIJOS_ANALITICA):
                out.append({"match": p, "category": ana}); continue
        out.append(p)
    cfg["cookiePatterns"] = out
    return cfg


def _reglas_canon(reglas):
    out = []
    for r in (reglas if isinstance(reglas, list) else []):
        if isinstance(r, dict) and r.get("match") and r.get("mode") != "notify":
            out.append((str(r.get("match")).lower().lstrip("*.").strip(),
                        str(r.get("path") or "").lower(), str(r.get("category") or "")))
    return sorted(set(out))


def huella_instalacion(cfg):
    """Lo que el panel mete en el codigo de instalacion (buildSnippet)."""
    g = cfg.get("gcm") if isinstance(cfg.get("gcm"), dict) else {}
    avanzado = g.get("mode") == "advanced"
    senales = []
    if avanzado:
        for c in cfg.get("categories") or []:
            if isinstance(c, dict):
                senales.append((str(c.get("id")), bool(c.get("locked")),
                                tuple(c.get("signals") or []) if isinstance(c.get("signals"), list) else ()))
    return json.dumps({
        "avanzado": avanzado,
        "espera": g.get("waitForUpdate") if avanzado else None,
        "redaccion": g.get("adsDataRedaction") if avanzado else None,
        "passthrough": g.get("urlPassthrough") if avanzado else None,
        "ns": cfg.get("namespace") if avanzado else None,
        "senales": senales,
        "version": cfg.get("consentVersion") or "",
        "reglas": _reglas_canon(cfg.get("autoBlock")),
    }, sort_keys=True, default=str)


UA_COMPROBAR = "Mozilla/5.0 (compatible; OptwardScanner/1.0; +https://optward.com)"


def comprueba_instalacion(html, site_id, cfg):
    """Compara el HTML publicado con la config guardada. Devuelve una lista de
    {estado: ok|aviso|error, texto, texto_en}. Solo lee: no cambia nada."""
    res = []
    def r(estado, es, en):
        res.append({"estado": estado, "texto": es, "texto_en": en})
    pos_bundle = html.find("consent-banner.js")
    if pos_bundle < 0:
        r("error", "Optward no esta instalado en esta pagina: no aparece consent-banner.js.",
                   "Optward is not installed on this page: consent-banner.js is not there.")
        return res
    m = re.search(r'__consentConfig\s*=\s*\{[^<]*?siteId\s*:\s*["\']([^"\']+)["\']', html)
    if not m:
        r("aviso", "No se encuentra el siteId en window.__consentConfig. El banner no sabra que configuracion cargar.",
                   "No siteId found in window.__consentConfig. The banner will not know which configuration to load.")
    elif m.group(1) != site_id:
        otro = m.group(1)[:40]
        r("error", "El codigo instalado es de OTRO sitio de Optward (%s), no de este (%s)." % (otro, site_id),
                   "The installed code belongs to ANOTHER Optward site (%s), not this one (%s)." % (otro, site_id))
    else:
        r("ok", "El codigo de instalacion es de este sitio.", "The install code belongs to this site.")
    # Orden: el bloque de Optward tiene que ir antes que Google y Meta.
    pos_cfg = html.find("__consentConfig")
    inicio = min([x for x in (pos_bundle, pos_cfg) if x >= 0])
    primeros = []
    for nombre, patron in (("Google Tag Manager", r"googletagmanager\.com/gtm\.js"),
                           ("Google Analytics (gtag.js)", r"googletagmanager\.com/gtag/js"),
                           ("Meta Pixel", r"connect\.facebook\.net")):
        mm = re.search(patron, html)
        if mm and mm.start() < inicio:
            primeros.append(nombre)
    if primeros:
        lista = ", ".join(primeros)
        r("error", "Esto aparece ANTES que el codigo de Optward y carga sin esperar al consentimiento: %s. "
                   "Mueve el codigo de Optward al principio del <head>." % lista,
                   "This appears BEFORE the Optward code and loads without waiting for consent: %s. "
                   "Move the Optward code to the top of the <head>." % lista)
    else:
        r("ok", "El codigo de Optward va antes que las etiquetas de Google y Meta.",
                "The Optward code comes before the Google and Meta tags.")
    # Etiqueta de Google escrita a mano en el HTML: el navegador la descarga
    # antes de que exista ningun bloqueador.
    for mm in re.finditer(r"<script\b[^>]*\bsrc=[\"'][^\"']*googletagmanager\.com/gtag/js[^>]*>", html, re.I):
        if "text/plain" not in mm.group(0).lower():
            r("aviso", "La etiqueta de Google Analytics esta escrita en el HTML: el navegador la descarga antes de "
                       "que Optward pueda pararla. Sustituyela por el bloque de \"Etiqueta de Google escrita en el HTML\".",
                       "The Google Analytics tag is written in the HTML: the browser downloads it before Optward can "
                       "stop it. Replace it with the block under \"Google tag written in the HTML\".")
            break
    # Cualquier otra etiqueta con regla de bloqueo pero escrita a mano en el
    # HTML: el lector de precarga del navegador la pide antes de que exista el
    # pre-bloqueador. No llega a ejecutarse, pero el tercero ya recibio la IP.
    # Es lo que pasa con el cargador de HubSpot en thefutureforward.com.
    reglas = [(str(x.get("match") or "").lower().lstrip("*."), str(x.get("category") or ""))
              for x in (cfg.get("autoBlock") if isinstance(cfg.get("autoBlock"), list) else [])
              if isinstance(x, dict) and x.get("match") and x.get("mode") != "notify"]
    escritas = []
    # Lo que va dentro de <noscript> o de un comentario no lo pide un navegador
    # con JavaScript (el pixel de LinkedIn y el iframe de GTM van ahi).
    visible = re.sub(r"<noscript\b.*?</noscript>|<!--.*?-->", "", html, flags=re.S | re.I)
    for mm in re.finditer(r"<(script|iframe|img)\b[^>]*?\bsrc\s*=\s*[\"']([^\"']+)[\"'][^>]*>", visible, re.I):
        etiqueta, src = mm.group(0), mm.group(2)
        if "text/plain" in etiqueta.lower() or "googletagmanager.com/gtag/js" in src:
            continue                    # neutralizada, o ya avisada arriba
        h = (urlparse(urljoin("https://sitio.invalid/", src)).hostname or "").lower()
        for m, cat in reglas:
            if m and (h == m or h.endswith("." + m)):
                escritas.append((h, cat))
                break
    if escritas:
        vistos = []
        for h, cat in escritas:
            if (h, cat) not in vistos:
                vistos.append((h, cat))
        lista = ", ".join("%s (%s)" % (h, cat) for h, cat in vistos[:8])
        r("aviso", "Estas etiquetas tienen regla de bloqueo pero estan escritas en el HTML, y el navegador las "
                   "descarga antes de que Optward pueda pararlas: %s. No llegan a ejecutarse, pero el tercero "
                   "recibe la IP del visitante. Cambia cada una a type=\"text/plain\" data-consent-src=\"(la URL)\" "
                   "data-consent-category=\"(la categoria)\" y quitale el src." % lista,
                   "These tags have a blocking rule but are written in the HTML, so the browser downloads them "
                   "before Optward can stop them: %s. They do not run, but the third party receives the visitor's "
                   "IP. Change each one to type=\"text/plain\" data-consent-src=\"(the URL)\" "
                   "data-consent-category=\"(the category)\" and remove its src." % lista)
    # Modo avanzado: el bloque en linea va dentro del codigo de instalacion.
    g = cfg.get("gcm") if isinstance(cfg.get("gcm"), dict) else {}
    cfg_av = g.get("mode") == "advanced"
    pag_av = "__consentDefaultSet" in html
    if cfg_av and not pag_av:
        r("error", "La configuracion esta en modo avanzado de Google, pero el codigo pegado en la pagina es el basico. "
                   "Vuelve a copiar el codigo de instalacion: hasta entonces el modo avanzado no funciona.",
                   "The configuration uses Google advanced mode, but the code on the page is the basic one. "
                   "Copy the install code again: until then advanced mode does not work.")
    elif pag_av and not cfg_av:
        r("aviso", "El codigo pegado en la pagina lleva el bloque del modo avanzado de Google, pero la configuracion "
                   "guardada no tiene \"gcm\": {\"mode\": \"advanced\"}. Si alguien vuelve a copiar el codigo desde el "
                   "panel, el modo avanzado desaparecera. Anade gcm a la configuracion.",
                   "The code on the page has the Google advanced mode block, but the saved configuration has no "
                   "\"gcm\": {\"mode\": \"advanced\"}. If someone copies the code from the panel again, advanced mode "
                   "will disappear. Add gcm to the configuration.")
    elif cfg_av:
        r("ok", "Modo avanzado de Google: la configuracion y el codigo coinciden.",
                "Google advanced mode: the configuration and the code match.")
    # Reglas del pre-bloqueador.
    # Se lee el array con un parser de JSON desde "autoBlock:", no con una
    # expresion regular que esperaba "]};" justo detras: en codigos antiguos
    # va otra clave despues (consentMode en edgnyc.com) y se daba por
    # ausente un pre-bloqueador que si estaba.
    reglas_pag = None
    mm = re.search(r"__consentConfig\s*=\s*\{[^<]*?\bautoBlock\s*:\s*(?=\[)", html, re.S)
    if mm:
        try:
            arr, _ = json.JSONDecoder().raw_decode(html, mm.end())
            reglas_pag = _reglas_canon(arr)
        except Exception:
            reglas_pag = None
    reglas_cfg = _reglas_canon(cfg.get("autoBlock"))
    if reglas_cfg and reglas_pag is None:
        n = len(reglas_cfg)
        r("error", "La configuracion tiene %d regla(s) de bloqueo, pero el codigo pegado no lleva el pre-bloqueador. "
                   "Vuelve a copiar el codigo de instalacion." % n,
                   "The configuration has %d blocking rule(s), but the code on the page has no pre-blocker. "
                   "Copy the install code again." % n)
    elif reglas_pag is not None and reglas_pag != reglas_cfg:
        faltan = ", ".join(x[0] for x in reglas_cfg if x not in reglas_pag)[:200]
        sobran = ", ".join(x[0] for x in reglas_pag if x not in reglas_cfg)[:200]
        r("error", "Las reglas de bloqueo del codigo pegado no son las de la configuracion "
                   "(faltan en la pagina: %s; sobran: %s). Vuelve a copiar el codigo de instalacion."
                   % (faltan or "ninguna", sobran or "ninguna"),
                   "The blocking rules in the code on the page differ from the configuration "
                   "(missing on the page: %s; extra: %s). Copy the install code again."
                   % (faltan or "none", sobran or "none"))
    elif reglas_cfg:
        n = len(reglas_cfg)
        r("ok", "Las %d regla(s) de bloqueo del codigo coinciden con la configuracion." % n,
                "The %d blocking rule(s) in the code match the configuration." % n)
    # Version de consentimiento (la usa el bloque en linea del modo avanzado).
    mv = re.search(r'__consentConfig\s*=\s*\{[^<]*?consentVersion\s*:\s*["\']([^"\']*)["\']', html)
    ver_cfg = str(cfg.get("consentVersion") or "")
    if mv and ver_cfg and mv.group(1) != ver_cfg:
        a_, b_ = mv.group(1)[:30], ver_cfg[:30]
        r("aviso", "El codigo pegado lleva la version \"%s\" y la configuracion \"%s\". Vuelve a copiar el codigo "
                   "para que coincidan." % (a_, b_),
                   "The code on the page has version \"%s\" and the configuration \"%s\". Copy the code again so "
                   "they match." % (a_, b_))
    return res

def hash_texto(txt):
    """El mismo FNV-1a de 32 bits, dos veces, que calcula el bundle.

    Se recalcula AQUI y no se cree el que llega. El texto se deduce entero de
    /api/config, que es publico, y la clave publica esta en el HTML del
    cliente: cualquiera podia calcular el hash del banner vigente y mandar ese
    hash con un texto inventado antes que el primer visitante. Como el guardado
    es "el primero gana", a partir de ahi todos los consentimientos de verdad
    de esa version apuntaban a un texto que el cliente nunca mostro, y el panel
    lo ensenaba como "lo que vio el visitante". La prueba se la quedaba quien
    llegase antes."""
    def fnv(semilla):
        h = semilla
        for ch in txt:
            cp = ord(ch)
            h ^= cp & 0xFF
            h = (h + ((h << 1) + (h << 4) + (h << 7) + (h << 8) + (h << 24))) & 0xFFFFFFFF
            alto = cp >> 8
            if alto:
                h ^= alto
                h = (h + ((h << 1) + (h << 4) + (h << 7) + (h << 8) + (h << 24))) & 0xFFFFFFFF
        return h & 0xFFFFFFFF
    return "%08x%08x" % (fnv(0x811C9DC5), fnv(0x01000193))


def limpia_config(v, hondo=0):
    """Quita las claves venenosas de un arbol de config, sin tocar el resto."""
    if hondo > 20:
        return v
    if isinstance(v, dict):
        return {k: limpia_config(x, hondo + 1) for k, x in v.items()
                if k not in VETADAS_JSON}
    if isinstance(v, list):
        return [limpia_config(x, hondo + 1) for x in v]
    return v


def modo_para(cfg, pais, region):
    """Que regimen le toca a este visitante: "optin" u "optout".

    Las reglas se miran de la mas concreta a la menos: primero "US-CA", luego
    "US", luego "EU", y si nada casa, el valor por defecto. Al reves, una regla
    de pais taparia siempre a la de su estado."""
    r = cfg.get("regions")
    if not isinstance(r, dict):
        r = {}
    defecto = r.get("default")
    if defecto not in ("optin", "optout"):
        # Sin configurar, manda el opt-in. Es el mas estricto de los dos: si la
        # config esta a medias o el borde no dice nada, equivocarse hacia pedir
        # permiso es recuperable, y equivocarse hacia no pedirlo no lo es.
        defecto = "optin"
    reglas = r.get("rules")
    if not isinstance(reglas, list):
        reglas = []

    # Sin pais no se aplica el defecto: se aplica el opt-in. El borde no
    # siempre sabe de donde viene alguien -- Cloudflare manda XX, Tor manda T1,
    # un proxy puede comerse la cabecera, y un despliegue sin CDN delante no
    # pone ninguna. Con la config que el propio panel recomienda
    # ({"default": "optout", "rules": [{"match": "EU", "mode": "optin"}]}), un
    # visitante de Madrid con VPN recibia opt-out y se le concedia todo antes
    # de tocar nada. "No se de donde es" tiene que caer del lado estricto, que
    # es el unico de los dos que se puede deshacer.
    if not pais:
        return "optin", "sin-region"

    claves = []
    if pais and region:
        claves.append("%s-%s" % (pais, region))
    if pais:
        claves.append(pais)
        if pais in EEE:
            claves.append("EU")
    for clave in claves:
        for regla in reglas:
            if not isinstance(regla, dict):
                continue
            if str(regla.get("match") or "").strip().upper() != clave:
                continue
            m = regla.get("mode")
            if m in ("optin", "optout"):
                return m, clave
    return defecto, ""


def es_de_extension(nombre):
    n = (nombre or "").strip().lower()
    return any(n.startswith(p) for p in EXTENSIONES_NAVEGADOR)


# Claves que no son del sitio ni dicen nada de el. A diferencia de las
# familias de abajo, estas no se agrupan: se tiran.
#   cb_theme_preview  nuestras, de la vista previa de temas del panel
#   convert-qa-       utillaje de pruebas de Convert, no toca a los visitantes
RUIDO_INVENTARIO = ("cb_theme_preview", "cb_inv_sesion", "convert-qa-")

def es_ruido(nombre):
    n = (nombre or "").strip().lower()
    return any(n.startswith(p) for p in RUIDO_INVENTARIO)


# Cookies cuyo nombre lleva dentro un numero que cambia en cada visita o en
# cada campana. Google Ads escribe _gd1770000000, y con un numero distinto por
# visitante el inventario de un sitio acaba con treinta y ocho filas que son
# todas la misma cookie. El patron que al final hay que escribir en la config
# es el prefijo, asi que se guarda el prefijo y punto.
#
# El corte es cuatro digitos. Arriba no vale subirlo: los identificadores de
# sitio de Hotjar de las cuentas viejas tienen cuatro (_hjSessionUser_3312) y
# con seis se escapaban. Abajo no vale bajarlo: nombres legitimos acaban en uno
# o dos digitos (_ga4, utm_2, s_sq1) y agruparlos borraria cookies distintas en
# una sola fila. Entre medias no hay nada conocido que se pierda.
_FAMILIA = re.compile(r"^([A-Za-z_][A-Za-z_\-]*?)[0-9]{4,}$")

def familia_de(nombre):
    """El nombre con el que se inventaria. Devuelve el prefijo si el nombre es
    de una familia numerada, y el nombre tal cual si no."""
    n = (nombre or "").strip()
    m = _FAMILIA.match(n)
    if m and len(m.group(1)) >= 2:
        return m.group(1)
    return n


# Otros gestores de consentimiento. No se filtran: que aparezcan significa que
# el sitio tiene o tuvo otro banner, y eso hay que mirarlo antes de limpiar.
OTROS_CMP = (
    ("optanon", "OneTrust"), ("onetrust", "OneTrust"),
    ("cookieyes", "CookieYes"), ("cky-", "CookieYes"),
    ("cmplz_", "Complianz"), ("cookielawinfo", "CookieLawInfo"),
    ("cookieconsent", "Cookie Consent"), ("cookie_notice_accepted", "Cookie Notice"),
    ("cookie_policy_accepted", "generico"), ("borlabs", "Borlabs"),
    ("_iub_", "iubenda"), ("euconsent", "IAB TCF"), ("didomi", "Didomi"),
    ("usercentrics", "Usercentrics"), ("axeptio", "Axeptio"),
)

def cmp_de(nombre):
    n = (nombre or "").strip().lower()
    for pref, quien in OTROS_CMP:
        if n.startswith(pref) or pref in n:
            return quien
    return None

def proveedor_de(nombre):
    """(proveedor, dominio) del que pone la cookie, o (None, None) si es propia.

    Se busca el prefijo mas largo que encaje: "_gat" debe ganar a "_ga" y
    "__hstc" a "__hs_", o se atribuiria al proveedor equivocado.
    """
    n = (nombre or "").strip().lower()
    if not n:
        return None, None
    mejor = None
    for pref, prov, dom in PROVEEDORES:
        p = pref.lower()
        if n.startswith(p) and (mejor is None or len(p) > len(mejor[0])):
            mejor = (p, prov, dom)
    return (mejor[1], mejor[2]) if mejor else (None, None)

# --- Catalogo ampliado (Open Cookie Database, Apache-2.0) ----------------
# Unas 2.250 entradas mas, en un archivo aparte para no inflar este modulo.
# Es un complemento: lo de arriba, que esta curado y en espanol, siempre gana.
# Si el archivo falta, el sistema sigue funcionando con las 75 de siempre.
ODB_EXACTAS = {}
ODB_PREFIJOS = []

def _cargar_odb():
    global ODB_EXACTAS, ODB_PREFIJOS
    ruta = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies-odb.json")
    try:
        with open(ruta, encoding="utf-8") as f:
            d = json.load(f)
        ODB_EXACTAS = d.get("exactas") or {}
        ODB_PREFIJOS = d.get("prefijos") or []
    except Exception as e:
        print("[catalogo] no se pudo cargar cookies-odb.json:", e)

_cargar_odb()


# --- Clasificacion asistida (P5) -----------------------------------------
# Patrones estructurales, para cuando ni el catalogo ni la procedencia saben
# nada. No adivinan el proveedor: solo reconocen la FORMA del nombre, que en
# los marcos de trabajo mas comunes es bastante estable. Van de mas especifico
# a mas general y cada uno dice por que, porque una sugerencia sin motivo no
# se puede revisar.
HEURISTICAS = [
    # (que buscar, donde, categoria, por que)
    (("utm_", "gclid", "fbclid", "msclkid", "ttclid"), "empieza", "marketing",
     "Guarda el identificador de una campana publicitaria."),
    (("_pk_", "_pk_id", "matomo"), "empieza", "analitica",
     "Patron de Matomo (analitica)."),
    (("ab_", "abtest", "_ab_", "optimize", "experiment", "variant"), "contiene", "analitica",
     "Nombre de prueba A/B: sirve para medir, no para que el sitio funcione."),
    (("consent", "cookieconsent", "gdpr", "cmp"), "contiene", "esencial",
     "Guarda la propia decision sobre cookies, que es esencial por definicion."),
    (("cart", "basket", "checkout", "carrito", "pedido", "order"), "contiene", "esencial",
     "Nombre de carrito o pedido: borrarla vaciaria la compra del visitante."),
    (("lang", "idioma", "locale", "currency", "moneda", "theme", "tema",
      "timezone", "country", "region"), "contiene", "funcional",
     "Guarda una preferencia de interfaz (idioma, moneda, tema)."),
    (("_utm", "_campaign", "referrer", "_source", "attribution"), "contiene", "marketing",
     "Guarda de donde vino el visitante, que es atribucion de campana."),
    (("visitor", "uid", "uuid", "guid", "deviceid", "clientid", "_id"), "contiene", "analitica",
     "Identificador persistente de visitante: sirve para reconocerlo entre visitas."),
]


def _por_heuristica(bajo):
    for agujas, modo, cat, por_que in HEURISTICAS:
        for a in agujas:
            if (bajo.startswith(a) if modo == "empieza" else a in bajo):
                return cat, por_que + " Deducido por el nombre, confirmalo."
    return None, None


def _por_autor(bajo, autor):
    """Hereda la categoria del script que escribio la cookie.

    Es la capa que mas desconocidas resuelve, y solo existe desde que el
    escaner anota quien escribe cada cookie: si la puso un script servido por
    google-analytics.com, y ese dominio esta en el catalogo como analitica, la
    cookie es analitica aunque su nombre no diga nada."""
    if not autor:
        return None, None
    try:
        host = urlparse(autor if "//" in autor else "http://" + autor).hostname or ""
    except Exception:
        return None, None
    if not host:
        return None, None
    cat, empresa, _ = clasificar_host(host)
    if not cat:
        return None, None
    quien = empresa or host
    return cat, ("La escribe un script de " + quien + " (" + host + "), que el "
                 "catalogo clasifica como " + cat + ". Deducido por procedencia.")


# --- Catalogo aprendido ---------------------------------------------------
# Cada vez que alguien clasifica una cookie a mano, se anota. La siguiente vez
# que aparezca, en este sitio o en otro, ya se propone sola. Es lo que hacen
# Complianz y Osano, y es la unica via para las cookies propias de cada
# empresa: ninguna base publica las va a traer.
#
# Se exige coincidencia de DOS sitios distintos antes de proponerla a un
# tercero. Con uno solo, un error de clasificacion se propagaria a todos los
# clientes, que es peor que no proponer nada.
MINIMO_SITIOS = 2


def aprende(c, site_id, nombre, categoria):
    n = (nombre or "").strip().lower()
    cat = (categoria or "").strip()
    if not n or not cat:
        return
    # Solo cuenta un sitio por cookie y categoria: si el mismo cliente la
    # reclasifica diez veces no vale por diez confirmaciones.
    ya = c.execute("SELECT 1 FROM cookies_found WHERE site_id<>? AND name=? "
                   "AND category=? AND status='asignada' LIMIT 1",
                   (site_id, nombre, cat)).fetchone()
    distintos = 2 if ya else 1
    t = now()
    fila = c.execute("SELECT sitios FROM catalogo_aprendido WHERE name=? AND category=?",
                     (n, cat)).fetchone()
    if fila:
        c.execute("UPDATE catalogo_aprendido SET sitios=?, ultima=? WHERE name=? AND category=?",
                  (max(fila["sitios"], distintos), t, n, cat))
    else:
        c.execute("INSERT INTO catalogo_aprendido(name,category,sitios,primera,ultima) "
                  "VALUES(?,?,?,?,?)", (n, cat, distintos, t, t))
    global _APRENDIDO
    _APRENDIDO = None            # se recarga sola en la siguiente consulta


# Lo aprendido vive en memoria: la pantalla de cookies clasifica cien nombres
# de golpe, y abrir SQLite en cada uno costaba 0,14 ms por cookie para algo que
# cambia una vez al dia. Se recarga cuando alguien ensena algo nuevo.
_APRENDIDO = None


def _recarga_aprendido():
    global _APRENDIDO
    try:
        c = db()
        _APRENDIDO = {r["name"]: (r["category"], r["sitios"])
                      for r in c.execute("SELECT name,category,sitios FROM catalogo_aprendido "
                                         "WHERE sitios>=? ORDER BY sitios", (MINIMO_SITIOS,))}
        c.close()
    except Exception:
        _APRENDIDO = {}
    return _APRENDIDO


def _por_aprendido(bajo):
    """Lo que ya clasificaron personas en otros sitios."""
    tabla = _APRENDIDO if _APRENDIDO is not None else _recarga_aprendido()
    hit = tabla.get(bajo)
    if not hit:
        return None, None
    return hit[0], ("Ya la clasificaron asi en otros " + str(hit[1]) +
                    " sitios. Viene de revision humana, no del catalogo.")


# De donde sale cada sugerencia. Viaja hasta el panel como un campo propio
# ("base") en vez de dejar que el navegador lo adivine leyendo la explicacion:
# el texto de la base abierta lo escribieron terceros y cambia con cada
# actualizacion del archivo, asi que cualquier regex sobre el acaba fallando en
# silencio y pintando una deduccion como si fuera un dato comprobado.
#
# IDENTIFICAN (el nombre completo esta en una lista):
#   "catalogo"  las 75 nuestras, revisadas a mano
#   "odb"       nombre exacto en la Open Cookie Database
#   "hosts"     dominio de tercero en whotracks.me (solo para kind=host)
# DEDUCEN (hay que confirmarlo antes de aprobar):
#   "odb-comodin" solo coincide el prefijo: "_ga" acierta en "_ga" y falla en
#                 "_gastos_envio", y la base no distingue una cosa de la otra
#   "aprendido"   lo clasificaron personas en otros sitios, no en este
#   "autor"       hereda la categoria del script que la escribio
#   "forma"       patron del nombre, ultimo recurso
BASES_DEDUCIDAS = ("odb-comodin", "aprendido", "autor", "forma")


def clasificar_cookie(nombre, autor=None, propio="", dominio="", httponly=False):
    """Devuelve (categoria_sugerida, explicacion, base).

    La explicacion nunca es None. 'base' dice de donde sale la sugerencia y
    vale "" cuando no hay ninguna; los valores estan arriba, en BASES_DEDUCIDAS
    y el comentario que la acompana.

    Cascada, de mas fiable a menos:

      1. catalogo propio, revisado a mano y en espanol
      2. nombre exacto en la base abierta
      3. comodines de la base abierta
      3b. lo que ya clasificaron personas en otros sitios (catalogo aprendido)
      4. QUIEN la escribio: si el script viene de un dominio catalogado, la
         cookie hereda su categoria. Necesita el escaner (P4)
      5. forma del nombre, como ultimo recurso

    Solo las dos primeras identifican: de la tercera en adelante se deduce, y
    la base lo dice para que el panel no las pinte igual."""
    n = (nombre or "").strip()
    if not n:
        return None, None, ""
    bajo = n.lower()
    for prefijo, tipo, desc in COOKIE_CATALOGO:
        if bajo.startswith(prefijo.lower()):
            return tipo, desc, "catalogo"
    hit = ODB_EXACTAS.get(bajo)
    if hit:
        return _red_seguridad(bajo, hit[0], hit[1], "odb")
    for pref, tipo, desc in ODB_PREFIJOS:     # ya vienen de mas largo a mas corto
        if pref and bajo.startswith(pref):
            # Coincide el prefijo, no el nombre. La explicacion que trae la
            # base abierta esta escrita como si la hubiera identificado, asi
            # que se dice aparte de donde sale.
            return _red_seguridad(bajo, tipo, desc, "odb-comodin")

    cat, expl = _por_aprendido(bajo)
    if cat:
        return _red_seguridad(bajo, cat, expl, "aprendido")

    # A partir de aqui ya no se identifica, se deduce. La red de seguridad
    # vigila igual: un nombre de sesion no se propone por mucho que la forma
    # o la procedencia apunten a otra cosa.
    cat, expl = _por_autor(bajo, autor)
    if cat:
        return _red_seguridad(bajo, cat, expl, "autor")
    cat, expl = _por_heuristica(bajo)
    if cat:
        return _red_seguridad(bajo, cat, expl, "forma")

    # Nadie sabe que es. Pero si el escaner vio quien la escribe, eso ya le
    # ahorra el trabajo mas lento al que tenga que revisarla: buscar a mano de
    # donde sale. No se sugiere categoria, solo se dice lo que se sabe.
    pista = _pista_autor(autor, propio, httponly)
    if pista:
        return None, pista, ""
    return None, _sin_autor(dominio, httponly, propio), ""


def _sin_autor(dominio="", httponly=False, propio=""):
    """Que decir cuando ni siquiera se sabe quien la escribe.

    Antes esto devolvia None y el panel rellenaba con una frase generica, lo que
    rompia la promesa de que toda cookie viene con una pista. Y hay bastante que
    decir: una cookie HttpOnly del propio dominio la pone el servidor por
    cabecera, que es un sitio concreto donde mirar, no un misterio."""
    dom = (dominio or "").strip().lstrip(".")
    base = (propio or "").strip().lower().lstrip(".")
    propia = bool(dom and base and
                  ".".join(dom.lower().split(".")[-2:]) == ".".join(base.split(".")[-2:]))

    if httponly and propia:
        return ("La pone vuestro propio servidor en una cabecera Set-Cookie, no "
                "un script: por eso no hay autor y por eso no se ve desde "
                "JavaScript. El banner no puede bloquearla; miradlo en el codigo "
                "del sitio o preguntad a quien lo mantiene.")
    if httponly:
        return ("La pone un servidor en una cabecera Set-Cookie" +
                (" desde " + dom if dom else "") + ", no un script, asi que no "
                "hay pila de llamadas que seguir. El banner no puede bloquear "
                "una cookie de servidor.")
    if propia:
        return ("Es vuestra: vive en vuestro dominio (" + dom + ") pero el "
                "escaner no vio que script la escribe, probablemente porque se "
                "puso antes de que arrancara el banner. Ningun catalogo publico "
                "puede saber que hace; la clasifica quien conozca la web.")
    if dom:
        return ("Sin catalogar y sin autor conocido. Vive en " + dom + ". "
                "Pasa el escaner para que intente ver quien la escribe; si "
                "sigue sin salir, suele ser del servidor.")
    return ("Sin catalogar y sin autor conocido. Pasa el escaner con navegador "
            "real: es lo que puede ver quien la escribe y si es del servidor.")


def _pista_autor(autor, propio="", httponly=False):
    """Que decirle a quien revisa cuando nadie sabe clasificar la cookie.

    Hay tres situaciones distintas y se parecen solo en que no hay sugerencia:
    la pone el propio sitio, la pone un tercero que el catalogo reconoce pero
    sobre el que no opina, o la pone alguien que no esta en el catalogo. A
    quien revisa le cambia el trabajo en cada caso, asi que se dicen aparte."""
    if not autor or autor in ("inline", "servidor"):
        return None
    try:
        host = urlparse(autor if "//" in autor else "http://" + autor).hostname or ""
    except Exception:
        return None
    if not host:
        return None

    base = (propio or "").strip().lower().lstrip(".")
    raiz = ".".join(host.lower().split(".")[-2:])
    propia = base and (host.lower() == base or raiz == ".".join(base.split(".")[-2:]))

    # Una cookie HttpOnly no la escribe ningun script: llega en una cabecera
    # Set-Cookie, y lo que el escaner apunto como "autor" es la URL de esa
    # respuesta. Decir "la escribe un script de X" seria falso, y ademas oculta
    # lo unico que importa saber aqui: que el banner no puede bloquearla.
    if httponly:
        if propia:
            return ("La pone vuestro propio servidor en una cabecera Set-Cookie "
                    "al responder " + host + ", no un script. El banner no puede "
                    "bloquearla ni borrarla: si no debe estar ahi antes del "
                    "consentimiento, se arregla en el servidor.")
        return ("La pone un servidor en una cabecera Set-Cookie, respondiendo "
                "desde " + host + ". No la escribe ningun script, asi que el "
                "banner no puede bloquearla.")

    if propia:
        return ("Es vuestra: la escribe vuestro propio sitio (" + host + "). "
                "Ningun catalogo publico puede saber que hace, asi que esta la "
                "clasifica quien conozca la web. Una vez hecho, no se vuelve a "
                "preguntar.")

    cat, empresa, _ = clasificar_host(host)
    if empresa:
        return ("La escribe " + empresa + " (" + host + "). El catalogo lo "
                "reconoce pero no propone bloquearlo, asi que la categoria de "
                "esta cookie la decides tu.")
    return ("Sin catalogar. La escribe un script de " + host + ", que tampoco "
            "esta en el catalogo de dominios. Mira que hace ese script para decidir.")


# Nombres que huelen a sesion, login o seguridad. La base abierta tiene
# "sessionid" como marketing y "auth_token" tambien: si alguien aplica esas
# sugerencias y el visitante rechaza marketing, el banner le borra la sesion y
# lo echa del sitio. Ante un nombre asi no sugerimos nada y lo decimos.
SOSPECHOSAS = ("session", "sess", "auth", "token", "csrf", "xsrf", "login",
               "logged", "sid", "jwt", "oauth", "saml", "identity", "secure")

def _red_seguridad(bajo, tipo, desc, base=""):
    if tipo == "esencial":
        return tipo, desc, base
    if any(x in bajo for x in SOSPECHOSAS):
        # Se veta la sugerencia, asi que tampoco hay base que ensenar: lo que
        # queda es una advertencia, no una propuesta a medio confirmar.
        return None, ("El nombre apunta a sesion o autenticacion. El catalogo "
                      "abierto la daba como '" + tipo + "', pero clasificarla ahi "
                      "y denegarla podria cerrar la sesion del visitante. "
                      "Comprueba quien la escribe antes de decidir."), ""
    return tipo, desc, base


# --- Dominios de rastreo (whotracks.me, CC BY 4.0) ----------------------
# Unos 5.000 dominios con su categoria y la empresa detras, en un archivo
# aparte para no inflar este modulo. Sirve para dos cosas: decir quien esta
# detras de un host de terceros que el inventario ya detecta, y proponer
# entradas de autoBlock que una persona aprueba en el panel.
# Si el archivo falta, el sistema arranca igual y no propone nada.
#
# Se eligio esta fuente sobre EasyPrivacy por medicion: sobre 28 hosts de
# terceros reales, EasyPrivacy reconocia el 14% y esta el 96%. EasyPrivacy
# casi nunca bloquea un host entero (para Analytics o Hotjar usa reglas de
# ruta), asi que deja fuera justo los nombres que mas importan aqui. Y su
# licencia obliga a compartir igual; esta es atribucion y nada mas.
DOMINIOS_RASTREO = {}
def _cargar_rastreo():
    global DOMINIOS_RASTREO
    ruta = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dominios-rastreo.json")
    try:
        with open(ruta, encoding="utf-8") as f:
            DOMINIOS_RASTREO = (json.load(f).get("dominios")) or {}
    except Exception as e:
        print("[rastreo] no se pudo cargar dominios-rastreo.json:", e)
_cargar_rastreo()


# Dominios que anadimos a mano al catalogo abierto. La base de WhoTracksMe no
# los trae todos, y cuando a un cliente le sale un dominio sin reconocer el
# panel no puede decirle nada util.
DOMINIOS_PROPIOS = {
    "whatconverts.com":         ["marketing", "WhatConverts", "seguimiento de llamadas"],
    "scripts.whatconverts.com": ["marketing", "WhatConverts", "seguimiento de llamadas"],
}


def clasificar_host(host):
    """(categoria_sugerida, empresa, explicacion) para un host de terceros.

    La categoria va vacia cuando el dominio se reconoce pero NO conviene
    proponerlo: infraestructura (jsDelivr, jQuery, Google Fonts), chats de
    soporte, reproductores de video. Reconocerlo igual sirve, porque el panel
    puede decir quien es y por que no se propone.

    Se sube por los niveles del nombre, de mas especifico a menos, igual que
    hace dominioBloqueado() en el bundle: para "stats.g.doubleclick.net" se
    prueba ese, luego "g.doubleclick.net", luego "doubleclick.net".
    """
    h = (host or "").strip().lower().strip(".")
    if not h or "." not in h:
        return None, None, None
    partes = h.split(".")
    for i in range(len(partes) - 1):
        clave = ".".join(partes[i:])
        # Los nuestros primero: estan revisados a mano y en castellano, y el
        # catalogo abierto puede traer el mismo dominio con menos detalle.
        hit = DOMINIOS_PROPIOS.get(clave) or DOMINIOS_RASTREO.get(clave)
        if not hit:
            continue
        categoria, empresa, grupo = (hit + ["", "", ""])[:3]
        quien = empresa or "un tercero"
        if categoria:
            return categoria, empresa, "%s (%s). Propuesto para bloquear." % (quien, grupo)
        if grupo in ("hosting", "cdn"):
            return None, empresa, ("%s: infraestructura (%s). Bloquearlo tumbaria "
                                   "el sitio, no se propone." % (quien, grupo))
        return None, empresa, ("%s (%s). Se reconoce, pero bloquearlo se nota en "
                               "pantalla, asi que se deja a tu criterio." % (quien, grupo))
    return None, None, None


# Secreto del servidor, para firmar los enlaces de vista previa. Se guarda una
# vez en la base y no sale de aqui: el bundle nunca lo ve, solo manda el token y
# el servidor dice si vale.
_SECRETO = None
def secreto_servidor():
    global _SECRETO
    if _SECRETO:
        return _SECRETO
    c = db()
    c.execute("CREATE TABLE IF NOT EXISTS ajustes(clave TEXT PRIMARY KEY, valor TEXT)")
    r = c.execute("SELECT valor FROM ajustes WHERE clave='secreto'").fetchone()
    if r:
        _SECRETO = r["valor"]
    else:
        _SECRETO = secrets.token_hex(32)
        c.execute("INSERT INTO ajustes(clave,valor) VALUES('secreto',?)", (_SECRETO,))
        c.commit()
    c.close()
    return _SECRETO


def firma_preview(site_id, caduca):
    msg = "%s|%s" % (site_id, caduca)
    return hmac.new(secreto_servidor().encode(), msg.encode(), hashlib.sha256).hexdigest()[:32]


def token_preview(site_id, horas=4):
    caduca = int(time.time()) + horas * 3600
    return "%d.%s" % (caduca, firma_preview(site_id, caduca))


def preview_valido(site_id, token):
    """La vista previa de temas no puede abrirla cualquiera.

    Antes bastaba con poner ?consentTheme= en la URL de un cliente: la barra
    flotante aparecia, se guardaba en localStorage sin caducidad y el parametro
    se borraba de la barra de direcciones, asi que el visitante ni sabia por que
    le habia cambiado el banner."""
    try:
        caduca, firma = str(token or "").split(".", 1)
        if int(caduca) < time.time():
            return False
        return hmac.compare_digest(firma, firma_preview(site_id, caduca))
    except Exception:
        return False


def huella_consentimiento(cfg):
    """Huella de lo que el visitante acepto: categorias y textos.

    Es lo que distingue un cambio de color de un cambio de lo consentido. Se
    miran el id, si esta bloqueada, la etiqueta y la descripcion de cada
    categoria, y el bloque de textos entero. Lo demas (colores, tipografias,
    posicion del banner) no cambia lo que se acepto."""
    cats = []
    for c in (cfg.get("categories") or []):
        if not isinstance(c, dict):
            continue
        cats.append([c.get("id"), bool(c.get("locked")), c.get("label"), c.get("desc")])
    datos = json.dumps({"c": cats, "t": cfg.get("texts") or {}},
                       sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(datos.encode("utf8")).hexdigest()[:16]


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")

def hash_pw(pw, salt):
    return hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 100000).hex()

def seed(c):
    salt = secrets.token_hex(16)
    pw = os.environ.get("ADMIN_PASSWORD", "admin")       # en produccion, definir la variable
    c.execute("INSERT INTO users(username,pw_hash,salt,created_at,role,status)"
              " VALUES(?,?,?,?,?,?)",
              ("admin", hash_pw(pw, salt), salt, now(), "super", "activo"))
    site_id = "site_" + secrets.token_hex(4)
    key = "pk_" + secrets.token_hex(16)
    c.execute("INSERT INTO sites VALUES(?,?,?,?,?)", (site_id, "Demo site", "localhost", "pro", now()))
    c.execute("INSERT INTO api_keys VALUES(?,?,?,?,?)", (key, site_id, "public", 1, now()))
    c.execute("INSERT INTO site_config VALUES(?,?,?,?)", (site_id, 1, json.dumps(DEFAULT_CONFIG), now()))
    c.execute("INSERT INTO site_owners VALUES(?,?)", ("admin", site_id))
    c.commit()
    print("\n" + "=" * 60)
    print("BASE CREADA. Credenciales del dashboard:")
    if os.environ.get("ADMIN_PASSWORD"):
        print("  usuario: admin    contrasena: la de ADMIN_PASSWORD")
    else:
        print("  usuario: admin    contrasena: admin   (cambiala)")
    print("Sitio demo:")
    print("  site_id : " + site_id)
    print("  API key : " + key)
    print("=" * 60 + "\n")

# ---------------------------------------------------------------- limites de uso
# Ventana deslizante en memoria, por IP y por cubo. Suficiente para una replica;
# al migrar a varias instancias esto se mueve a Redis o al borde.
# ---------------------------------------------------------------- DETECTOR
# Lee la portada del sitio del cliente y deduce tipografia, color de accion,
# fondo y radios. Reglas simples sobre el HTML y el CSS, sin IA.
#
# Un endpoint que descarga una URL que manda el usuario es un riesgo clasico
# (SSRF): sirve para que alguien use tu servidor como trampolin hacia la red
# interna. De ahi las comprobaciones de abajo.

import socket, ipaddress, urllib.request, urllib.error
from urllib.parse import urljoin

DET_MAX_BYTES = 1_500_000      # 1,5 MB por recurso
DET_TIMEOUT   = 6              # segundos
DET_MAX_CSS   = 4              # hojas enlazadas que se miran

DET_PERMITIR = set(filter(None, (os.environ.get("DETECT_ALLOW_HOSTS") or "").split(",")))

def _ip_publica(host):
    """False si el nombre resuelve a una direccion privada, local o reservada."""
    if host in DET_PERMITIR:   # escotilla solo para pruebas automaticas
        return True
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:
        return False
    for inf in infos:
        try:
            ip = ipaddress.ip_address(inf[4][0])
        except ValueError:
            return False
        if (ip.is_private or ip.is_loopback or ip.is_link_local or
                ip.is_reserved or ip.is_multicast or ip.is_unspecified):
            return False
    return True

def det_normaliza(url):
    url = (url or "").strip()
    if not url:
        return None, "Falta la URL."
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    p = urlparse(url)
    if p.scheme not in ("http", "https"):
        return None, "Solo http o https."
    if not p.hostname:
        return None, "URL invalida."
    if not _ip_publica(p.hostname):
        return None, "Ese dominio no es publico."
    return url, None

def det_baja(url, ua="ConsentBanner-Detector/1.0"):
    """Descarga un recurso con limite de tamano y sin seguir a sitios privados."""
    req = urllib.request.Request(url, headers={
        "User-Agent": ua,
        "Accept": "text/html,text/css,*/*",
    })
    with urllib.request.urlopen(req, timeout=DET_TIMEOUT) as r:
        destino = r.geturl()
        if not _ip_publica(urlparse(destino).hostname or ""):
            raise ValueError("redireccion a un destino no publico")
        datos = r.read(DET_MAX_BYTES + 1)
    if len(datos) > DET_MAX_BYTES:
        datos = datos[:DET_MAX_BYTES]
    return datos.decode("utf-8", "ignore")

def _color_valido(c):
    c = c.strip().lower()
    if c in ("transparent", "inherit", "currentcolor", "none", "#fff", "#ffffff",
             "#000", "#000000", "white", "black"):
        return None
    m = re.match(r"^#([0-9a-f]{3}|[0-9a-f]{6})$", c)
    if m:
        h = m.group(1)
        if len(h) == 3:
            h = "".join(ch * 2 for ch in h)
        return "#" + h.upper()
    m = re.match(r"^rgba?\(\s*(\d+)[,\s]+(\d+)[,\s]+(\d+)", c)
    if m:
        r, g, b = (int(m.group(i)) for i in (1, 2, 3))
        if (r, g, b) in ((255, 255, 255), (0, 0, 0)):
            return None
        return "#%02X%02X%02X" % (r, g, b)
    return None

def _resuelve_var(fam, todo, saltos=3):
    """Devuelve la familia lista para usar, o "" si no sirve.

    Sustituye var(--x) por el valor de --x declarado en cualquier parte del CSS,
    hasta tres saltos para las cadenas tipo --font: var(--font-sans). Si queda
    algun var() sin resolver, se descarta: una familia a medias es peor que
    ninguna, porque el banner acabaria con texto "var(--algo)" en el CSS.
    """
    for _ in range(saltos):
        if "var(" not in fam:
            break
        def _uno(m):
            nom = re.escape(m.group(1))
            d = re.search(r"--" + nom + r"\s*:\s*([^;}]+)", todo, re.I)
            # var(--x, fallback): si no hay declaracion, vale el respaldo.
            return (d.group(1).strip() if d else (m.group(2) or "")).strip()
        fam = re.sub(r"var\(\s*--([A-Za-z0-9_-]+)\s*(?:,([^()]*))?\)", _uno, fam).strip()
    fam = re.sub(r"\s+", " ", fam).strip().strip(",").strip()
    if not fam or "var(" in fam:
        return ""
    return fam


def det_analiza(html, css):
    todo = css + "\n" + html
    out = {}

    # Tipografia: la primera font-family de body o :root, que es la del sitio.
    # Se prueban varias fuentes por orden y se acepta la primera que de una
    # familia utilizable. Antes bastaba que la de body fuera un var() para que
    # no se detectara nada, y eso es justo lo que escribe media web moderna.
    pistas = [
        r"(?:^|[},])\s*(?:body|html|:root)[^{}]*\{[^{}]*font-family\s*:\s*([^;}]+)",
        r"font-family\s*:\s*([^;}]+)",
    ]
    for pista in pistas:
        for m in re.finditer(pista, todo, re.I):
            fam = _resuelve_var(re.sub(r"\s+", " ", m.group(1)).strip().rstrip(";"), todo)
            if fam:
                out["fontFamily"] = fam
                break
        if "fontFamily" in out:
            break

    # Color de accion: el color de fondo mas repetido entre botones y enlaces,
    # descartando blancos y negros, que no dicen nada de la marca.
    cand = {}
    for m in re.finditer(r"(\.?btn[^{}]*|a[^{}]*|button[^{}]*)\{([^{}]*)\}", todo, re.I):
        for c in re.findall(r"background(?:-color)?\s*:\s*([^;}]+)", m.group(2), re.I):
            v = _color_valido(c)
            if v:
                cand[v] = cand.get(v, 0) + 1
    if not cand:
        for c in re.findall(r"background(?:-color)?\s*:\s*([^;}]+)", todo, re.I):
            v = _color_valido(c)
            if v:
                cand[v] = cand.get(v, 0) + 1
    if cand:
        out["accent"] = max(cand.items(), key=lambda kv: kv[1])[0]

    # Fondo de la pagina: claro u oscuro, para elegir la superficie del banner.
    m = re.search(r"(?:^|[},])\s*body[^{}]*\{[^{}]*background(?:-color)?\s*:\s*([^;}]+)", todo, re.I)
    fondo = _color_valido(m.group(1)) if m else None
    if fondo:
        r = int(fondo[1:3], 16); g = int(fondo[3:5], 16); b = int(fondo[5:7], 16)
        out["surface"] = "dark" if (0.2126*r + 0.7152*g + 0.0722*b) < 110 else "light"
    else:
        out["surface"] = "light"

    # Radios: el valor mas repetido manda.
    rad = {}
    for c in re.findall(r"border-radius\s*:\s*([0-9.]+)px", todo, re.I):
        try:
            rad[round(float(c))] = rad.get(round(float(c)), 0) + 1
        except ValueError:
            pass
    if rad:
        px = max(rad.items(), key=lambda kv: kv[1])[0]
        out["radius"] = "rectas" if px <= 1 else ("suaves" if px <= 10 else "redondeadas")
    else:
        out["radius"] = "rectas"
    return out

def det_detectar(url):
    url, err = det_normaliza(url)
    if err:
        return {"error": err}
    try:
        html = det_baja(url)
    except Exception as e:
        return {"error": "No se pudo leer la pagina: " + str(e)[:120]}

    css = ""
    hojas = re.findall(r"<link[^>]+rel=[\"']?stylesheet[\"']?[^>]*>", html, re.I)
    enlaces = []
    for h in hojas:
        m = re.search(r"href=[\"']([^\"']+)[\"']", h, re.I)
        if m:
            enlaces.append(urljoin(url, m.group(1)))
    for e in enlaces[:DET_MAX_CSS]:
        try:
            if _ip_publica(urlparse(e).hostname or ""):
                css += "\n" + det_baja(e)
        except Exception:
            pass
    for m in re.finditer(r"<style[^>]*>(.*?)</style>", html, re.S | re.I):
        css += "\n" + m.group(1)

    r = det_analiza(html, css)
    r["url"] = url
    r["hojas"] = len(enlaces[:DET_MAX_CSS])
    return r

LIMITES = {
    "consent": (60, 60),    # 60 registros por minuto y por IP
    "login":   (20, 300),   # 20 intentos de login por 5 minutos y por IP
    "config":  (120, 60),   # 120 lecturas de config por minuto y por IP
    "cookies": (90, 60),    # 90 envios de inventario por minuto y por IP
    "detect":  (10, 300),   # 10 detecciones por 5 minutos y por IP: descarga webs ajenas
    "registro": (5, 900),   # 5 altas por 15 minutos y por IP: endpoint publico
    "aviso":   (30, 60),    # 30 avisos de instalacion por minuto y por IP
}
_hits = {}
_hits_lock = threading.Lock()

def rate_ok(bucket, ip):
    if bucket not in LIMITES:       # bucket sin configurar: no se limita, pero no se cae
        return True
    tope, ventana = LIMITES[bucket]
    ahora = time.time()
    clave = (bucket, ip)
    with _hits_lock:
        t = [x for x in _hits.get(clave, []) if ahora - x < ventana]
        if len(_hits) > 5000:            # poda para que el dict no crezca sin fin
            for k in [k for k, v in _hits.items() if not v or ahora - v[-1] > 3600]:
                _hits.pop(k, None)
        if len(t) >= tope:
            _hits[clave] = t
            return False
        t.append(ahora)
        _hits[clave] = t
        return True

# Rangos publicados por Cloudflare (https://www.cloudflare.com/ips/, ultima
# actualizacion de su lista: 28 sep 2023). Cambian muy pocas veces; si un dia
# cambian, se anaden aqui sin tocar nada mas.
CLOUDFLARE_RANGOS = [ipaddress.ip_network(r) for r in (
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22",
    "141.101.64.0/18", "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20",
    "197.234.240.0/22", "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
    "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
    "2400:cb00::/32", "2606:4700::/32", "2803:f800::/32", "2405:b500::/32",
    "2405:8100::/32", "2a06:98c0::/29", "2c0f:f248::/32")]

# Hay un proxy de confianza delante (el de Railway) que escribe en
# X-Forwarded-For quien le abrio la conexion. Sin proxy delante esa cabecera la
# escribe el propio cliente y no vale nada: en local se usa la conexion.
CONFIAR_PROXY = os.environ.get(
    "CONFIAR_PROXY", "1" if os.environ.get("RAILWAY_ENVIRONMENT") else "0") == "1"


def es_cloudflare(ip):
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(a in red for red in CLOUDFLARE_RANGOS)


def _ip_valida(txt):
    try:
        return str(ipaddress.ip_address((txt or "").strip()))
    except ValueError:
        return ""


def _ip_publica_global(ip):
    try:
        return ipaddress.ip_address(ip).is_global
    except ValueError:
        return False


def ip_cliente(handler):
    """La IP del visitante, sin fiarse de nada que pueda escribir el.

    Delante hay dos capas: Cloudflare y el borde de Railway. Railway pisa
    X-Real-IP y X-Forwarded-For con lo que ve, pero no documenta del todo como
    (a veces anade un salto interno 100.64.x al final de X-Forwarded-For). Por
    eso no se depende de una posicion fija:

      1. Si en la cadena aparece un borde de Cloudflare, la IP es
         CF-Connecting-IP, que Cloudflare pisa siempre y nadie puede falsear
         pasando por el.
      2. Si no (alguien entra directo al dominio de Railway), X-Real-IP, que
         pone el borde de Railway con la IP que le abrio la conexion.
      3. Si tampoco, la primera IP publica de X-Forwarded-For (lo de antes).

    Nunca se queda con una IP interna (100.64.x, 10.x...): eso juntaria a
    todos los visitantes en uno y el limitador los cortaria a todos a la vez.
    Sin proxy de confianza delante (en local), la conexion y punto."""
    par = handler.client_address[0]
    if not CONFIAR_PROXY:
        return par
    xri = _ip_valida(handler.headers.get("X-Real-IP", ""))
    xff = [ip for ip in (_ip_valida(x) for x in
                         handler.headers.get("X-Forwarded-For", "").split(",")) if ip]
    cf = _ip_valida(handler.headers.get("CF-Connecting-IP", ""))
    saltos = ([xri] if xri else []) + xff
    if cf and any(es_cloudflare(ip) for ip in saltos):
        return cf
    if xri and _ip_publica_global(xri):
        return xri
    for ip in xff:
        if _ip_publica_global(ip):
            return ip
    return xri or (xff[0] if xff else par)


def diagnostico_ip(handler):
    """Lo que ve el servidor de una peticion, para comprobar ip_cliente en
    produccion sin adivinar como llegan las cabeceras."""
    return {"ip_que_se_guarda": ip_cliente(handler),
            "conexion": handler.client_address[0],
            "confiar_proxy": CONFIAR_PROXY,
            "X-Real-IP": handler.headers.get("X-Real-IP", ""),
            "X-Forwarded-For": handler.headers.get("X-Forwarded-For", ""),
            "CF-Connecting-IP": handler.headers.get("CF-Connecting-IP", "")}

def host_de(url):
    """Devuelve el host de un Origin/Referer, sin esquema ni puerto."""
    if not url:
        return ""
    try:
        h = urlparse(url).hostname or ""
    except Exception:
        return ""
    return h.lower()



def migra_cookies_found(c):
    """Anade kind/party/page a bases que vienen de versiones anteriores.
    SQLite no tiene "ADD COLUMN IF NOT EXISTS", asi que se mira antes."""
    cols = {r["name"] for r in c.execute("PRAGMA table_info(cookies_found)")}
    for col, defecto in (("kind", "'cookie'"), ("party", "'first'"), ("page", "''")):
        if col not in cols:
            c.execute("ALTER TABLE cookies_found ADD COLUMN %s TEXT DEFAULT %s" % (col, defecto))
    c.commit()

def normaliza_dominios(txt):
    """Limpia lo que escriba el cliente y devuelve una lista sin duplicados.

    Se aceptan comas, espacios o saltos de linea como separadores, y se quita
    lo que sobra: protocolo, "www.", puerto, ruta, barra final y mayusculas.
    Sin esto, guardar "https://midominio.com/" hacia que la comprobacion de
    origen no encontrara nunca el host y devolviera 403.
    """
    fuera = []
    for trozo in re.split(r"[,\s]+", txt or ""):
        d = trozo.strip().lower()
        if not d:
            continue
        d = re.sub(r"^[a-z][a-z0-9+.-]*://", "", d)   # protocolo
        d = d.split("/")[0]                            # ruta
        d = d.split("?")[0].split("#")[0]
        d = d.split("@")[-1]                           # usuario:clave@
        d = re.sub(r":\d+$", "", d)                    # puerto
        d = d.rstrip(".")
        if d.startswith("www."):
            d = d[4:]
        # Un dominio valido: etiquetas separadas por puntos. Deja pasar
        # "localhost" porque se usa en desarrollo.
        if d != "localhost" and not re.match(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$", d):
            continue
        if d not in fuera:
            fuera.append(d)
    return fuera

def origen_permitido(origin_host, propio_host, dominios):
    """El dominio del sitio se guarda al crearlo; si esta vacio, no se valida.
    Se acepta el dominio exacto, sus subdominios, y el host del propio backend
    (para el sitio demo, que se sirve desde aqui)."""
    if not origin_host:                       # peticion sin Origin: no verificable
        return True
    if origin_host == propio_host:
        return True
    if not dominios:                          # sitio sin dominio configurado
        return True
    for d in [x.strip().lower() for x in dominios.split(",") if x.strip()]:
        if origin_host == d or origin_host.endswith("." + d):
            return True
    return False

# ---------------------------------------------------------------- utilidades
def public_key_for(c, site_id):
    r = c.execute("SELECT key FROM api_keys WHERE site_id=? AND kind='public' AND active=1", (site_id,)).fetchone()
    return r["key"] if r else None

# ------------------------------------------------------------ P6. Vigilancia
# Un aviso es un cambio respecto al escaneo anterior. Nunca un estado.
QUE_ES = {"identificadores": "identificadores",
          "huella": "datos de huella digital",
          "busqueda": "lo que escribe el visitante en el buscador"}
# De mas a menos grave. Si se ordena alfabeticamente sale "huella,
# identificadores", que empieza la frase por lo menos importante.
ORDEN_QUE = ["identificadores", "busqueda", "huella"]
TOPE_AVISOS = 12          # por escaneo. Doce lineas se leen; cuarenta no.


def _lista_que(claves):
    claves = sorted(claves, key=lambda x: ORDEN_QUE.index(x)
                    if x in ORDEN_QUE else 9)
    return ", ".join(QUE_ES.get(x, x) for x in claves)


def _lo_cubre(host, reglas):
    """Si alguna regla de bloqueo del sitio alcanza a este host.

    Importa para la redaccion, no para el aviso: un dominio nuevo que nadie
    habia bloqueado es alguien que metio un script; uno que SI estaba en la
    lista y aparece igualmente es un bloqueo que ha dejado de funcionar, y eso
    se arregla de otra manera. Decir "nuevo" en el segundo caso manda a la
    persona a anadir una regla que ya estaba puesta."""
    host = (host or "").lower().strip(".")
    partes = host.split(".")
    sufijos = {".".join(partes[i:]) for i in range(len(partes))}
    for r in reglas:
        m = (r.get("match") if isinstance(r, dict) else r) or ""
        m = str(m).lower().strip().lstrip("*.").strip(".")
        if m and m in sufijos:
            return True
    return False


def compara_fotos(vieja, nueva, reglas=None):
    """Que ha cambiado entre dos escaneos. Devuelve la lista de avisos.

    Lo dificil aqui no es encontrar diferencias, es callarse las que no
    importan. Un escaneo tiene decenas de numeros que bailan solos entre una
    vuelta y otra (cuantas peticiones, en que orden, que CDN respondio). Si se
    avisa de todo eso, en un mes nadie abre la campana, y entonces volvemos a
    enterarnos de las cosas por una carta. Solo se avisa de cuatro cosas."""
    reglas = reglas or []
    avisos = []
    v_ter = set(vieja.get("terceros") or [])
    n_ter = set(nueva.get("terceros") or [])
    v_rec = vieja.get("recibieron") or {}
    n_rec = nueva.get("recibieron") or {}

    mudos = []
    for host in sorted(n_ter - v_ter):
        recibio = n_rec.get(host) or []
        if not recibio:
            mudos.append(host)
            continue
        que = _lista_que(recibio)
        if _lo_cubre(host, reglas):
            avisos.append({
                "tipo": "bloqueo_roto", "host": host, "gravedad": "alta",
                "titulo": "El bloqueo de %s ha dejado de funcionar" % host,
                "detalle": ("Esta en tu lista de bloqueo y aun asi ha recibido %s "
                            "antes de que el visitante decidiera. Suele significar "
                            "que la etiqueta esta escrita directamente en el HTML de "
                            "la plantilla: el navegador la pide al leerla, y a eso no "
                            "llega el bloqueo. Hay que quitarla del HTML." % que)})
        else:
            avisos.append({
                "tipo": "nuevo_receptor", "host": host, "gravedad": "alta",
                "titulo": "%s es nuevo y recibe datos sin permiso" % host,
                "detalle": ("En el escaneo anterior no aparecia. Ahora recibe %s "
                            "antes de que el visitante decida. Si no sabes quien lo "
                            "ha puesto, pregunta en marketing antes de bloquearlo: "
                            "casi siempre es una etiqueta nueva." % que)})

    # Un dominio que ya estaba pero que ANTES no recibia nada y ahora si. Es el
    # cambio mas facil de pasar por alto mirando el informe, porque el numero
    # de terceros no se mueve.
    for host in sorted(n_ter & v_ter):
        nuevo_que = sorted(set(n_rec.get(host) or []) - set(v_rec.get(host) or []))
        if not nuevo_que:
            continue
        que = _lista_que(nuevo_que)
        avisos.append({
            "tipo": "mas_datos", "host": host, "gravedad": "alta",
            "titulo": "%s ha empezado a recibir mas de lo que recibia" % host,
            "detalle": ("Ya aparecia antes, pero no recibia %s y ahora si, antes de "
                        "que el visitante decida. El numero de terceros no ha "
                        "cambiado: mirando solo el informe esto no se ve." % que)})

    v_ck = set(vieja.get("cookies") or [])
    for nombre in sorted(set(nueva.get("cookies") or []) - v_ck):
        avisos.append({
            "tipo": "cookie_nueva", "host": "", "gravedad": "media",
            "titulo": "Cookie nueva antes del consentimiento: %s" % nombre,
            "detalle": ("Se escribe sin que nadie haya decidido nada y no estaba en "
                        "el escaneo anterior. Clasificala en Cookies detectadas: "
                        "mientras este sin clasificar, el banner no sabe si puede "
                        "borrarla." % ())})

    # Los dominios nuevos que no recibieron nada van juntos en una sola linea.
    # Suelen ser un CDN o un servidor de imagenes, y una linea para cada uno es
    # exactamente el ruido que hace que se deje de mirar esto.
    if mudos:
        avisos.append({
            "tipo": "nuevos_mudos", "host": "", "gravedad": "baja",
            "titulo": "%d dominio%s nuevo%s, sin datos identificativos"
                      % (len(mudos), "s" if len(mudos) > 1 else "",
                         "s" if len(mudos) > 1 else ""),
            "detalle": ("Se contactaron sin permiso pero no recibieron "
                        "identificadores, ni huella, ni la busqueda: %s"
                        % ", ".join(mudos[:12]))})

    orden = {"alta": 0, "media": 1, "baja": 2}
    avisos.sort(key=lambda a: orden.get(a["gravedad"], 3))
    if len(avisos) > TOPE_AVISOS:
        resto = len(avisos) - TOPE_AVISOS
        avisos = avisos[:TOPE_AVISOS]
        avisos.append({
            "tipo": "mas", "host": "", "gravedad": "baja",
            "titulo": "y %d cambio%s mas" % (resto, "s" if resto > 1 else ""),
            "detalle": "Estan todos en el informe completo de este escaneo."})
    return avisos


def genera_avisos(c, site_id, job_id, foto):
    """Compara la foto recien llegada con la del escaneo anterior y guarda los
    avisos. Devuelve cuantos ha creado.

    El primer escaneo de un sitio no genera ninguno: no hay con que comparar, y
    volcar treinta avisos el primer dia es la forma mas rapida de que alguien
    apague esto."""
    if not foto or foto.get("muro"):
        return 0
    prev = c.execute("SELECT datos FROM scan_jobs WHERE site_id=? AND id<? "
                     "AND datos IS NOT NULL AND datos<>'' "
                     "ORDER BY id DESC LIMIT 1", (site_id, job_id)).fetchone()
    if not prev:
        return 0
    try:
        vieja = json.loads(prev["datos"])
    except Exception:
        return 0
    reglas = []
    fila = c.execute("SELECT json FROM site_config WHERE site_id=?", (site_id,)).fetchone()
    if fila:
        try:
            reglas = (json.loads(fila["json"]).get("autoBlock") or [])
        except Exception:
            reglas = []
    avisos = compara_fotos(vieja, foto, reglas)
    for a in avisos:
        c.execute("INSERT INTO avisos(site_id,job_id,tipo,host,titulo,detalle,"
                  "gravedad,cuando,visto) VALUES(?,?,?,?,?,?,?,?,0)",
                  (site_id, job_id, a["tipo"], a["host"], a["titulo"][:200],
                   a["detalle"][:600], a["gravedad"], now()))
    return len(avisos)


def encola_vigilancia(c):
    """El reloj. Encola los escaneos programados que ya tocan.

    Corre cuando el worker pide trabajo, no en un hilo aparte. Asi no hay un
    temporizador que mantener vivo ni un cron que configurar en Railway, y el
    unico momento en que alguien pregunta "hay algo que hacer" es justo el
    momento en que hay alguien para hacerlo. Si el worker esta parado no se
    acumula nada: al volver mira la fecha y encola una vez, no una por dia
    perdido."""
    hoy = datetime.datetime.now(datetime.timezone.utc)
    for v in c.execute("SELECT * FROM vigilancia WHERE activa=1").fetchall():
        dias = max(1, int(v["dias"] or 7))
        if v["ultimo"]:
            try:
                ult = datetime.datetime.fromisoformat(v["ultimo"].replace("Z", "+00:00"))
                if (hoy - ult).total_seconds() < dias * 86400:
                    continue
            except Exception:
                pass
        abierto = c.execute("SELECT id FROM scan_jobs WHERE site_id=? AND "
                            "estado IN ('pendiente','corriendo') LIMIT 1",
                            (v["site_id"],)).fetchone()
        if abierto:
            continue
        url = con_esquema(v["url"])
        if not url:
            dom = (c.execute("SELECT domain FROM sites WHERE site_id=?",
                             (v["site_id"],)).fetchone() or {"domain": ""})["domain"] or ""
            dom = dom.split(",")[0].strip()
            if not dom:
                continue
            url = dom if dom.startswith("http") else "https://" + dom
        c.execute("INSERT INTO scan_jobs(site_id,url,paginas,estado,pedido,quien) "
                  "VALUES(?,?,?,?,?,?)",
                  (v["site_id"], url[:300], max(1, min(40, int(v["paginas"] or 8))),
                   "pendiente", now(), "vigilancia"))
        c.execute("UPDATE vigilancia SET ultimo=? WHERE site_id=?", (now(), v["site_id"]))



def con_esquema(url):
    """Una URL que el navegador pueda abrir. Desde el panel llega lo que la
    persona escribio, y lo normal es escribir "fcm.com": sin https:// el
    escaner fallaba con "Cannot navigate to invalid URL" y no veia nada."""
    url = (url or "").strip()
    if url and not re.match(r"^[a-z][a-z0-9+.-]*://", url, re.I):
        url = "https://" + url.lstrip("/")
    return url


# ---------------------------------------------------------------- HTTP handler
class H(BaseHTTPRequestHandler):
    def _rechaza(self, code, obj, suave):
        """Un rechazo de las rutas que llama el bundle en el sitio del cliente.

        Con suave, el bundle nuevo lo pide: va como 200 con el codigo dentro.
        Un 4xx lo pinta el navegador en rojo en la consola del cliente ("Failed
        to load resource: 403") y eso no lo puede callar ningun script; el
        cliente abria DevTools y creia que algo estaba roto. El bundle lee
        "rechazo" y actua igual que con el codigo HTTP. Sin suave (bundles
        viejos en cache, llamadas a mano) sigue siendo el 4xx de siempre."""
        if suave:
            d = dict(obj or {}); d["rechazo"] = code
            return self._send(200, d)
        return self._send(code, obj)

    def _send(self, code, obj=None, ctype="application/json", raw=None, cookie=None,
              headers=None):
        self.send_response(code)
        ruta = urlparse(self.path).path
        # CORS abierto solo donde lo necesita el banner de los clientes (la API
        # publica y los archivos estaticos). El panel no se llama nunca desde
        # otro origen, asi que no tiene por que decir que se puede.
        if not (ruta.startswith("/dash") or ruta.startswith("/api/scan/")):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Api-Key")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        if ctype.startswith("text/html"):
            # Ninguna pagina de Optward se mete en un iframe de otra web: sin
            # esto se podia montar el panel debajo de una pagina trampa y
            # hacer pulsar botones sin que se viera (clickjacking).
            self.send_header("X-Frame-Options", "SAMEORIGIN")
            self.send_header("Content-Security-Policy", "frame-ancestors 'self'")
        if SECURE_COOKIES:
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        body = raw if raw is not None else json.dumps(obj if obj is not None else {}).encode()
        if isinstance(body, str):
            body = body.encode()
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length", 0))
        except ValueError:
            return {}
        if n <= 0 or n > MAX_CUERPO:     # do_POST ya corto los grandes con 413
            return {}
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return {}

    def _user(self):
        ck = http.cookies.SimpleCookie(self.headers.get("Cookie", ""))
        if "dash" not in ck:
            return None
        c = db()
        r = c.execute("SELECT username, created_at FROM sessions WHERE token=?",
                      (ck["dash"].value,)).fetchone()
        # Una sesion caduca a los SESION_DIAS de abrirse. Antes no caducaba
        # nunca: una cookie robada servia hasta que se cambiara la contrasena.
        if r and (not r["created_at"] or r["created_at"] < hace(dias=SESION_DIAS)):
            c.execute("DELETE FROM sessions WHERE token=?", (ck["dash"].value,))
            c.commit(); c.close()
            return None
        c.close()
        return r["username"] if r else None

    def _role(self, user):
        if not user:
            return None
        c = db()
        r = c.execute("SELECT role FROM users WHERE username=?", (user,)).fetchone()
        c.close()
        return (r["role"] if r else None) or "user"

    def _es_super(self, user):
        return self._role(user) == "super"

    def _es_admin(self, user):
        # Un super es tambien administrador: hereda todo lo que puede un admin.
        return self._role(user) in ("admin", "super")

    def _owns(self, user, site_id):
        if self._es_super(user):
            return True          # solo el super llega a todos los sitios
        c = db()
        r = c.execute("SELECT 1 FROM site_owners WHERE username=? AND site_id=?", (user, site_id)).fetchone()
        c.close()
        return bool(r)

    def do_OPTIONS(self):
        self._send(204)

    # ---- GET ----
    def do_GET(self):
        u = urlparse(self.path)
        p, q = u.path, parse_qs(u.query)
        # "/" es la web publica de Optward; el panel vive en /dashboard.
        if p == "/":
            return self._file("index.html")
        if p == "/dashboard":
            return self._file("dashboard.html")
        if p == "/api/config":
            return self.api_config(q)
        if p == "/dash/users":
            return self.dash_users_list()
        if p == "/dash/pending":
            return self.dash_pending_list()
        if p == "/dash/me":
            return self.dash_me()
        if p == "/dash/site/detect":
            return self.dash_detect(q)
        if p == "/dash/site/get":
            return self.dash_site_get(q)
        if p == "/dash/site/logs":
            return self.dash_site_logs(q)
        if p == "/dash/diagnostico-ip":
            u = self._user()
            if not u or not self._es_super(u):
                return self._send(401, {"error": "no auth"})
            return self._send(200, diagnostico_ip(self))
        if p == "/dash/site/instalacion":
            return self.dash_instalacion(q)
        if p == "/dash/site/logs.csv":
            return self.dash_site_logs_csv(q)
        if p == "/dash/site/cookies":
            return self.dash_site_cookies(q)
        if p == "/dash/site/scan/estado":
            return self.dash_scan_estado(q)
        if p == "/dash/site/scan/informe":
            return self.dash_scan_informe(q)
        if p == "/dash/site/preview-token":
            return self.dash_preview_token(q)
        if p == "/dash/site/avisos":
            return self.dash_avisos(q)
        return self._file(p.lstrip("/"))  # servir estaticos (sitio-demo.html, consent-banner.js)

    # ---- POST ----
    def do_POST(self):
        p = urlparse(self.path).path
        try:
            largo = int(self.headers.get("Content-Length", 0) or 0)
        except ValueError:
            largo = 0
        if largo > MAX_CUERPO:
            # Sin leer el cuerpo: se responde y se cierra la conexion.
            self.close_connection = True
            return self._send(413, {"error": "peticion demasiado grande"})
        if p == "/api/consent":
            return self.api_consent()
        if p == "/api/aviso-instalacion":
            return self.api_aviso_instalacion()
        if p == "/api/cookies":
            return self.api_cookies()
        if p == "/dash/login":
            return self.dash_login()
        # Registro abierto: desactivado a peticion del cliente. Las cuentas se
        # crean desde la pestaña Users y punto. El endpoint era publico, asi que
        # cualquiera podia dejar solicitudes que nadie iba a mirar. El codigo del
        # flujo se conserva intacto por si algun dia se quiere abrir.
        if p == "/dash/register" and REGISTRO_ABIERTO:
            return self.dash_register()
        if p == "/dash/pending/resolve":
            return self.dash_pending_resolve()
        if p == "/dash/logout":
            return self.dash_logout()
        if p == "/dash/site/create":
            return self.dash_site_create()
        if p == "/dash/site/save":
            return self.dash_site_save()
        if p == "/dash/site/delete":
            return self.dash_site_delete()
        if p == "/dash/users/create":
            return self.dash_user_create()
        if p == "/dash/users/delete":
            return self.dash_user_delete()
        if p == "/dash/users/assign":
            return self.dash_user_assign()
        if p == "/dash/users/password":
            return self.dash_user_password()
        if p == "/dash/password":
            return self.dash_password()
        if p == "/dash/site/domain":
            return self.dash_site_domain()
        if p == "/dash/site/cookies/classify":
            return self.dash_cookies_classify()
        if p == "/dash/site/cookies/clear":
            return self.dash_cookies_clear()
        if p == "/dash/site/cookies/apply":
            return self.dash_cookies_apply()
        if p == "/dash/site/scan":
            return self.dash_scan_pedir()
        if p == "/dash/site/scan/cancelar":
            return self.dash_scan_cancelar()
        if p == "/dash/site/rechazos/ignorar":
            return self.dash_rechazos_ignorar()
        if p == "/dash/site/avisos/visto":
            return self.dash_avisos_visto()
        if p == "/dash/site/vigilancia":
            return self.dash_vigilancia()
        if p == "/api/scan/cola":
            return self.api_scan_cola()
        if p == "/dash/site/hosts/apply":
            return self.dash_hosts_apply()
        self._send(404, {"error": "not found"})

    # ---- estaticos ----
    PUBLIC_FILES = {"index.html", "dashboard.html", "sitio-demo.html",
                    "consent-banner.js",
                    "optward-logo-4x.png", "optward-logo-reversed-4x.png",
                    # El navegador pide /favicon.ico por su cuenta, sin que
                    # ninguna etiqueta lo enlace (pestañas restauradas, lectores
                    # de feeds, bots). Por eso este queda en la raiz aunque el
                    # resto de los iconos viva en static/icons/.
                    "favicon.ico"}

    # Carpetas que se sirven enteras. Se listan por prefijo y no archivo por
    # archivo: agregar un icono nuevo no deberia obligar a tocar el backend.
    # Las extensiones siguen acotadas, asi que aunque alguien deje un .py o un
    # .db ahi dentro por error, no se publica.
    PUBLIC_DIRS = ("static/",)
    PUBLIC_DIR_EXTS = {".png", ".svg", ".ico", ".webmanifest",
                       ".css", ".js", ".json", ".woff2"}

    def _file(self, rel):
        rel = rel.split("?")[0]
        # Se normaliza ANTES de mirar la lista blanca. Con un prefijo de
        # carpeta de por medio el orden importa: "static/../backend.py" empieza
        # por "static/" pero apunta afuera, y resolverlo primero lo deja en
        # "backend.py", que no esta permitido.
        path = os.path.normpath(os.path.join(HERE, rel))
        if not path.startswith(HERE + os.sep) or not os.path.isfile(path):
            return self._send(404, {"error": "not found"})
        rel = os.path.relpath(path, HERE).replace(os.sep, "/")
        ext = os.path.splitext(path)[1]
        if rel not in self.PUBLIC_FILES and not (
                rel.startswith(self.PUBLIC_DIRS)
                and ext in self.PUBLIC_DIR_EXTS):
            return self._send(404, {"error": "not found"})
        ctype = {".html": "text/html; charset=utf-8", ".js": "text/javascript",
                 ".css": "text/css", ".json": "application/json",
                 ".png": "image/png", ".ico": "image/x-icon",
                 ".svg": "image/svg+xml",
                 ".webmanifest": "application/manifest+json"}.get(
                     ext, "application/octet-stream")
        # Sin cabeceras de cache el navegador aplica su heuristica y se queda
        # con la copia vieja: al publicar un dashboard nuevo el cliente seguia
        # viendo el anterior sin enterarse. El HTML no se guarda nunca; los
        # demas se revalidan con ETag, asi que casi siempre solo viaja un 304
        # y no el archivo entero.
        st = os.stat(path)
        etag = '"%x-%x"' % (int(st.st_mtime), st.st_size)
        if ext == ".html":
            cache = "no-store"
        else:
            cache = "no-cache"
            if self.headers.get("If-None-Match") == etag:
                return self._send(304, raw=b"", ctype=ctype,
                                  headers={"ETag": etag, "Cache-Control": cache})
        cab = {"ETag": etag, "Cache-Control": cache}
        # Solo en la pagina de pruebas: una cookie HttpOnly puesta por cabecera.
        # Sin ella no hay forma de probar en local ni la captura por CDP del
        # escaner ni el aviso de "esta la pone el servidor, el banner no puede
        # bloquearla", que es justo el caso que mas cuesta ver y el que mas se
        # malinterpreta. No se pone en ninguna otra pagina.
        if rel == "sitio-demo.html":
            cab["Set-Cookie"] = "demo_sesion_servidor=1; Path=/; HttpOnly; SameSite=Lax"
        with open(path, "rb") as f:
            self._send(200, raw=f.read(), ctype=ctype, headers=cab)

    # ---- API publica ----
    def api_config(self, q):
        suave = (q.get("suave") or [""])[0] == "1"
        if not rate_ok("config", ip_cliente(self)):
            return self._rechaza(429, {"error": "demasiadas peticiones"}, suave)
        site_id = (q.get("site_id") or [""])[0]
        c = db()
        r = c.execute("SELECT json FROM site_config WHERE site_id=?", (site_id,)).fetchone()
        if not r:
            c.close(); return self._rechaza(404, {"error": "site not found"}, suave)
        # Tambien al servir, no solo al guardar: una config escrita antes de
        # este arreglo sigue en la base.
        cfg = limpia_config(json.loads(r["json"]))
        cfg = normaliza_patrones(cfg)
        cfg["siteId"] = site_id
        cfg["publicKey"] = public_key_for(c, site_id)
        # La vista previa solo se concede con un token firmado por nosotros. El
        # bundle no puede comprobar la firma (no tiene el secreto, ni debe), asi
        # que la comprobacion viaja de vuelta en la config que ya pedia igual.
        # Se BORRA antes de mirar el token. Si no, bastaba con escribir
        # "_preview": true en el JSON del sitio desde el panel para que la
        # vista previa quedara abierta a todos los visitantes para siempre, y
        # la firma HMAC no pintaba nada.
        cfg.pop("_preview", None)
        tk = (q.get("preview") or [""])[0]
        if tk:
            cfg["_preview"] = preview_valido(site_id, tk)
        # La region la resuelve el servidor, no el navegador: la cabecera la
        # pone el borde y aqui es donde se puede leer. El bundle recibe ya
        # decidido que regimen le toca, para no tener que saber geografia.
        pais, reg = region_de(self.headers)
        modo, regla = modo_para(cfg, pais, reg)
        cfg["_region"] = {"country": pais, "region": reg, "mode": modo, "rule": regla}
        c.close()
        # La respuesta ya NO es la misma para todo el mundo, asi que no se
        # puede cachear por URL a secas: sin Vary, el primer visitante que pase
        # por un CDN le deja su regimen cacheado a todos los que vengan detras.
        # Un visitante de Madrid podria recibir el opt-out de Texas.
        self._send(200, cfg, headers={
            # TODAS las cabeceras que puede mirar region_de, de pais y de
            # region. Antes solo iban tres de las seis de pais y ninguna de
            # region: un despliegue con Fastly, o uno que distinga por estado,
            # le servia a todo el mundo el regimen del primer visitante.
            "Vary": ", ".join(CAB_PAIS + CAB_REGION),
            "Cache-Control": "private, max-age=0, no-store"})

    def api_consent(self):
        data = self._body()
        suave = isinstance(data, dict) and data.get("suave") is True
        if not rate_ok("consent", ip_cliente(self)):
            return self._rechaza(429, {"error": "demasiadas peticiones"}, suave)
        site_id = data.get("site_id")
        key = self.headers.get("X-Api-Key")
        c = db()
        valid = c.execute("SELECT 1 FROM api_keys WHERE key=? AND site_id=? AND kind='public' AND active=1",
                          (key, site_id)).fetchone()
        if not valid:
            anota_rechazo(c, site_id, "clave",
                          host_de(self.headers.get("Origin") or self.headers.get("Referer")))
            c.close(); return self._rechaza(401, {"error": "invalid site_id or api key"}, suave)
        # La API key viaja en el HTML del cliente, asi que es publica por diseno:
        # el dominio del sitio es la segunda barrera contra registros falsificados.
        row = c.execute("SELECT domain FROM sites WHERE site_id=?", (site_id,)).fetchone()
        origen = host_de(self.headers.get("Origin") or self.headers.get("Referer"))
        propio = host_de("http://" + (self.headers.get("Host") or ""))
        if not origen_permitido(origen, propio, row["domain"] if row else ""):
            anota_rechazo(c, site_id, "dominio", origen)
            c.close(); return self._rechaza(403, {"error": "origen no autorizado para este site_id"}, suave)
        # El registro es una prueba: solo entra lo que el bundle puede mandar.
        # Antes se guardaba cualquier cosa ("hola", categorias como texto), y
        # con la clave publica del HTML cualquiera podia llenar el historial de
        # un cliente de decisiones sin sentido que el panel contaba igual.
        limpio, fallo = valida_registro(data)
        if fallo:
            anota_rechazo(c, site_id, "formato", origen)
            c.close(); return self._rechaza(400, {"error": "registro invalido: " + fallo}, suave)
        data.update(limpio)
        cid = data.get("consent_id") or str(uuid.uuid4())
        # APPEND-ONLY: solo INSERT, nunca UPDATE/DELETE.
        # La cabecera manda sobre lo que diga el cuerpo: el navegador la envia
        # solo, asi que no depende de que el bundle la reporte bien.
        cab = (self.headers.get("Sec-GPC") or "").strip() == "1"
        gpc = 1 if (cab or data.get("gpc") is True) else 0
        # La region y el regimen se recalculan AQUI con las cabeceras de esta
        # misma peticion, y no se cogen de lo que mande el navegador: el
        # registro es la prueba de que se le pregunto bien a esta persona, y
        # una prueba que el propio interesado puede escribir no prueba nada.
        pais_l, reg_l, fuente_l = procedencia(self.headers)
        cfg_l = c.execute("SELECT json FROM site_config WHERE site_id=?",
                          (site_id,)).fetchone()
        modo_l = ""
        if cfg_l:
            try:
                modo_l, _ = modo_para(json.loads(cfg_l["json"]), pais_l, reg_l)
            except Exception:
                modo_l = ""
        region_l = ("%s-%s" % (pais_l, reg_l)) if (pais_l and reg_l) else pais_l
        # La ruta se vuelve a limpiar AQUI aunque el bundle ya la mande sin
        # query: lo que llega por la red es del navegador, y basta con una
        # peticion a mano para meter un correo en el registro. Un registro de
        # consentimiento con datos personales de mas es lo contrario de lo que
        # este producto vende.
        pagina = str(data.get("page") or "")[:300].split("?")[0].split("#")[0]
        texto = data.get("text")
        # El hash que llega se descarta y se calcula de nuevo sobre el texto
        # recibido. Si el par no cuadra, el texto no se guarda y la fila del
        # registro se queda sin hash: mejor una prueba que falta que una
        # prueba falsa.
        thash = ""
        if isinstance(texto, str) and texto:
            # Se trunca ANTES de hashear, porque es lo truncado lo que se
            # guarda: si no, el texto almacenado no reproduciria su hash.
            texto = texto[:20000]
            thash = hash_texto(texto)
            recibido = str(data.get("text_hash") or "")[:40]
            if recibido and recibido != thash:
                print("[consent] el hash que mando el navegador no cuadra con su "
                      "texto (site=%s, recibido=%s, calculado=%s): se usa el "
                      "calculado" % (site_id, recibido, thash))
        if thash and texto:
            # INSERT OR IGNORE: el primero gana. Ya no importa quien llegue
            # antes, porque el hash sale del texto y no del que lo manda.
            c.execute("INSERT OR IGNORE INTO textos_consentimiento"
                      "(site_id,hash,texto,primera_vez,veces) VALUES(?,?,?,?,0)",
                      (site_id, thash, texto, now()))
            c.execute("UPDATE textos_consentimiento SET veces=veces+1 "
                      "WHERE site_id=? AND hash=?", (site_id, thash))
        c.execute("INSERT INTO consent_logs(consent_id,site_id,choice,categories,version_texto,language,ts,ip,user_agent,gpc,region,modo,pagina,texto_hash,region_fuente)"
                  " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (cid, site_id, data.get("choice"), json.dumps(data.get("categories")),
                   data.get("version"), data.get("language"), now(),
                   ip_cliente(self), self.headers.get("User-Agent", ""), gpc,
                   region_l, modo_l, pagina, thash, fuente_l))
        c.commit(); c.close()
        self._send(200, {"consent_id": cid, "ts": now()})

    # ---- Dashboard ----
    def dash_login(self):
        if not rate_ok("login", ip_cliente(self)):
            return self._send(429, {"error": "demasiados intentos, espera unos minutos"})
        d = self._body()
        c = db()
        r = c.execute("SELECT pw_hash,salt,status FROM users WHERE username=?", (d.get("username", ""),)).fetchone()
        if not r or hash_pw(d.get("password", ""), r["salt"]) != r["pw_hash"]:
            c.close(); return self._send(401, {"error": "credenciales invalidas"})
        # La contrasena es correcta, pero la cuenta todavia no esta aprobada.
        # Se comprueba DESPUES de la contrasena: si no, cualquiera podria
        # averiguar que cuentas existen probando nombres.
        if (r["status"] or "activo") != "activo":
            c.close(); return self._send(403, {"error": "tu cuenta todavia esta pendiente de aprobacion"})
        token = secrets.token_hex(24)
        c.execute("INSERT INTO sessions VALUES(?,?,?)", (token, d["username"], now()))
        c.commit(); c.close()
        # De paso se limpian las caducadas de todo el mundo, para que la tabla
        # no crezca sin fin.
        c2 = db(); c2.execute("DELETE FROM sessions WHERE created_at < ?", (hace(dias=SESION_DIAS),))
        c2.commit(); c2.close()
        ck = "dash=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Lax%s" % (
            token, SESION_DIAS * 86400, "; Secure" if SECURE_COOKIES else "")
        self._send(200, {"ok": True}, cookie=ck)

    # ---- Alta de cuenta (publico) -----------------------------------------
    # Cualquiera puede pedir una cuenta de administrador, pero nace PENDIENTE:
    # no puede iniciar sesion hasta que un super la aprueba. Asi el formulario
    # puede estar abierto sin que una alta cree acceso por si sola.
    def dash_register(self):
        if not rate_ok("registro", ip_cliente(self)):
            return self._send(429, {"error": "demasiadas solicitudes, espera un rato"})
        d = self._body()
        nombre = (d.get("username") or "").strip().lower()
        pw = d.get("password") or ""
        if not re.match(r"^[a-z0-9._-]{3,32}$", nombre):
            return self._send(400, {"error": "usuario: de 3 a 32 caracteres, letras, numeros, punto, guion o guion bajo"})
        if len(pw) < 8:
            return self._send(400, {"error": "la contrasena debe tener al menos 8 caracteres"})
        c = db()
        if c.execute("SELECT 1 FROM users WHERE username=?", (nombre,)).fetchone():
            # Mismo mensaje y mismo codigo que el alta buena: desde fuera no se
            # puede distinguir un nombre ocupado de uno libre.
            c.close(); return self._send(200, {"ok": True, "pendiente": True})
        salt = secrets.token_hex(16)
        c.execute("INSERT INTO users(username,pw_hash,salt,created_at,role,status)"
                  " VALUES(?,?,?,?,?,?)",
                  (nombre, hash_pw(pw, salt), salt, now(), "admin", "pendiente"))
        c.commit(); c.close()
        self._send(200, {"ok": True, "pendiente": True})

    def dash_pending_list(self):
        if not self._solo_super():
            return
        c = db()
        filas = [dict(r) for r in c.execute(
            "SELECT username, created_at FROM users WHERE status='pendiente' ORDER BY created_at")]
        c.close()
        self._send(200, {"rows": filas, "total": len(filas)})

    def dash_pending_resolve(self):
        """Aprueba o rechaza una solicitud. Rechazar borra la fila: la persona
        puede volver a pedirla, y no dejamos cuentas muertas ocupando nombre."""
        yo = self._solo_super()
        if not yo:
            return
        d = self._body()
        nombre = (d.get("username") or "").strip().lower()
        accion = d.get("accion")
        if accion not in ("aprobar", "rechazar"):
            return self._send(400, {"error": "accion debe ser aprobar o rechazar"})
        c = db()
        r = c.execute("SELECT status FROM users WHERE username=?", (nombre,)).fetchone()
        if not r or r["status"] != "pendiente":
            c.close(); return self._send(404, {"error": "no hay ninguna solicitud con ese nombre"})
        if accion == "aprobar":
            rol = "super" if d.get("role") == "super" else "admin"
            c.execute("UPDATE users SET status='activo', role=? WHERE username=?", (rol, nombre))
        else:
            c.execute("DELETE FROM users WHERE username=?", (nombre,))
        c.commit(); c.close()
        self._send(200, {"ok": True, "username": nombre, "accion": accion})

    def dash_logout(self):
        ck = http.cookies.SimpleCookie(self.headers.get("Cookie", ""))
        if "dash" in ck:
            c = db(); c.execute("DELETE FROM sessions WHERE token=?", (ck["dash"].value,)); c.commit(); c.close()
        self._send(200, {"ok": True}, cookie="dash=; Path=/; Max-Age=0")

    def dash_me(self):
        u = self._user()
        if not u:
            return self._send(401, {"error": "no auth"})
        c = db()
        # Solo el super ve el catalogo entero. Un admin ve lo que tenga asignado
        # en site_owners, igual que un usuario normal.
        if self._es_super(u):
            rows = c.execute("SELECT site_id,name,domain,plan FROM sites ORDER BY name").fetchall()
        else:
            rows = c.execute("SELECT s.site_id,s.name,s.domain,s.plan FROM sites s "
                             "JOIN site_owners o ON o.site_id=s.site_id WHERE o.username=?", (u,)).fetchall()
        sites = []
        for r in rows:
            d = dict(r); d["publicKey"] = public_key_for(c, r["site_id"]); sites.append(d)
        c.close()
        self._send(200, {"username": u, "sites": sites, "role": self._role(u)})

    # ---- Gestion de usuarios (solo admin) ---------------------------------
    # El acceso a un sitio se decide en site_owners, que ya se comprueba en
    # cada endpoint. Aqui solo se administra esa tabla; no hay que tocar nada
    # mas para que un usuario deje de ver un sitio.

    def _solo_admin(self):
        """Devuelve el usuario si es admin o super; si no, responde y devuelve None."""
        u = self._user()
        if not u:
            self._send(401, {"error": "no auth"}); return None
        if not self._es_admin(u):
            self._send(403, {"error": "hace falta ser administrador"})
            return None
        return u

    def _solo_super(self):
        """Lo reservado al dueno de la instalacion: gestionar cuentas, borrar
        sitios y escribir CSS a medida. Un admin normal recibe 403."""
        u = self._user()
        if not u:
            self._send(401, {"error": "no auth"}); return None
        if not self._es_super(u):
            self._send(403, {"error": "solo el super administrador puede hacer esto"})
            return None
        return u

    def dash_users_list(self):
        if not self._solo_super():
            return
        c = db()
        users = []
        # Las cuentas pendientes no se listan aqui: viven en la bandeja de
        # solicitudes, y mezclarlas con las activas invita a asignarles sitios
        # a gente que todavia no tiene acceso.
        for r in c.execute("SELECT username, role, created_at FROM users "
                           "WHERE status IS NULL OR status='activo' ORDER BY username").fetchall():
            sids = [x["site_id"] for x in c.execute(
                "SELECT site_id FROM site_owners WHERE username=?", (r["username"],)).fetchall()]
            users.append({"username": r["username"], "role": r["role"] or "user",
                          "created_at": r["created_at"], "sites": sids})
        sitios = [dict(x) for x in c.execute(
            "SELECT site_id, name FROM sites ORDER BY name").fetchall()]
        c.close()
        self._send(200, {"users": users, "sites": sitios})

    def dash_user_create(self):
        if not self._solo_super():
            return
        d = self._body()
        nombre = (d.get("username") or "").strip().lower()
        pw = d.get("password") or ""
        rol = d.get("role") if d.get("role") in ("super", "admin") else "user"
        if not re.match(r"^[a-z0-9._-]{3,32}$", nombre):
            return self._send(400, {"error": "usuario: de 3 a 32 caracteres, letras, numeros, punto, guion o guion bajo"})
        if len(pw) < 8:
            return self._send(400, {"error": "la contrasena debe tener al menos 8 caracteres"})
        c = db()
        if c.execute("SELECT 1 FROM users WHERE username=?", (nombre,)).fetchone():
            c.close(); return self._send(400, {"error": "ese usuario ya existe"})
        salt = secrets.token_hex(16)
        # Una cuenta creada a mano por el super nace activa: no tiene sentido
        # que tenga que aprobar su propia alta.
        c.execute("INSERT INTO users(username,pw_hash,salt,created_at,role,status)"
                  " VALUES(?,?,?,?,?,?)",
                  (nombre, hash_pw(pw, salt), salt, now(), rol, "activo"))
        for sid in (d.get("sites") or []):
            if c.execute("SELECT 1 FROM sites WHERE site_id=?", (sid,)).fetchone():
                c.execute("INSERT OR IGNORE INTO site_owners VALUES(?,?)", (nombre, sid))
        c.commit(); c.close()
        self._send(200, {"ok": True, "username": nombre})

    def dash_user_delete(self):
        yo = self._solo_super()
        if not yo:
            return
        nombre = (self._body().get("username") or "").strip().lower()
        if nombre == yo:
            return self._send(400, {"error": "no puedes borrarte a ti mismo"})
        c = db()
        if not c.execute("SELECT 1 FROM users WHERE username=?", (nombre,)).fetchone():
            c.close(); return self._send(404, {"error": "ese usuario no existe"})
        # Nunca dejar la instalacion sin ningun super: es el unico rol que
        # aprueba altas y gestiona cuentas.
        if self._es_super(nombre):
            n = c.execute("SELECT COUNT(*) n FROM users WHERE role='super'").fetchone()["n"]
            if n <= 1:
                c.close(); return self._send(400, {"error": "es el unico super administrador que queda"})
        c.execute("DELETE FROM users        WHERE username=?", (nombre,))
        c.execute("DELETE FROM site_owners  WHERE username=?", (nombre,))
        c.execute("DELETE FROM sessions     WHERE username=?", (nombre,))   # cerrarle la sesion
        c.commit(); c.close()
        self._send(200, {"ok": True})

    def dash_user_assign(self):
        """Reemplaza la lista completa de sitios de un usuario."""
        yo = self._solo_super()
        if not yo:
            return
        d = self._body()
        nombre = (d.get("username") or "").strip().lower()
        sids = d.get("sites") or []
        c = db()
        if not c.execute("SELECT 1 FROM users WHERE username=?", (nombre,)).fetchone():
            c.close(); return self._send(404, {"error": "ese usuario no existe"})
        c.execute("DELETE FROM site_owners WHERE username=?", (nombre,))
        n = 0
        for sid in sids:
            if c.execute("SELECT 1 FROM sites WHERE site_id=?", (sid,)).fetchone():
                c.execute("INSERT OR IGNORE INTO site_owners VALUES(?,?)", (nombre, sid)); n += 1
        c.commit(); c.close()
        self._send(200, {"ok": True, "sites": n})

    def dash_user_password(self):
        """El admin fija una contrasena nueva sin conocer la anterior."""
        if not self._solo_super():
            return
        d = self._body()
        nombre = (d.get("username") or "").strip().lower()
        pw = d.get("password") or ""
        if len(pw) < 8:
            return self._send(400, {"error": "la contrasena debe tener al menos 8 caracteres"})
        c = db()
        if not c.execute("SELECT 1 FROM users WHERE username=?", (nombre,)).fetchone():
            c.close(); return self._send(404, {"error": "ese usuario no existe"})
        salt = secrets.token_hex(16)
        c.execute("UPDATE users SET pw_hash=?, salt=? WHERE username=?",
                  (hash_pw(pw, salt), salt, nombre))
        c.execute("DELETE FROM sessions WHERE username=?", (nombre,))   # se cierran sus sesiones
        c.commit(); c.close()
        self._send(200, {"ok": True})

    def dash_site_create(self):
        u = self._solo_admin()
        if not u:
            return
        d = self._body()
        name = (d.get("name") or "").strip()
        if not name:
            return self._send(400, {"error": "el nombre del sitio es obligatorio"})
        if len(name) > 80:
            return self._send(400, {"error": "el nombre no puede pasar de 80 caracteres"})
        # Dominios: coma como separador, sin espacios ni entradas vacias.
        dominios = ",".join(normaliza_dominios(d.get("domain")))
        site_id = "site_" + secrets.token_hex(4)
        key = "pk_" + secrets.token_hex(16)
        c = db()
        c.execute("INSERT INTO sites VALUES(?,?,?,?,?)", (site_id, name, dominios, "free", now()))
        c.execute("INSERT INTO api_keys VALUES(?,?,?,?,?)", (key, site_id, "public", 1, now()))
        c.execute("INSERT INTO site_config VALUES(?,?,?,?)", (site_id, 1, json.dumps(DEFAULT_CONFIG), now()))
        c.execute("INSERT INTO site_owners VALUES(?,?)", (u, site_id))
        c.commit(); c.close()
        self._send(200, {"site_id": site_id, "publicKey": key})

    def dash_detect(self, q):
        """Lee la portada del sitio y propone marca. Solo con sesion iniciada."""
        u = self._user()
        if not u:
            return self._send(401, {"error": "no auth"})
        if not rate_ok("detect", ip_cliente(self)):
            return self._send(429, {"error": "demasiadas detecciones, espera un poco"})
        r = det_detectar((q.get("url") or [""])[0])
        return self._send(400 if r.get("error") else 200, r)

    def dash_cookies_clear(self):
        """Vacia el inventario de un sitio. Util cuando viene contaminado de
        pruebas: el filtro nuevo evita ensuciar mas, pero no limpia lo viejo."""
        u = self._user()
        d = self._body()
        site_id = (d.get("site_id") or "").strip()
        if not u or not self._owns(u, site_id):
            return self._send(401, {"error": "no auth"})
        c = db()
        n = c.execute("SELECT COUNT(*) n FROM cookies_found WHERE site_id=?", (site_id,)).fetchone()["n"]
        c.execute("DELETE FROM cookies_found WHERE site_id=?", (site_id,))
        c.commit(); c.close()
        self._send(200, {"ok": True, "borradas": n})

    def dash_site_get(self, q):
        u = self._user(); site_id = (q.get("site_id") or [""])[0]
        if not u or not self._owns(u, site_id):
            return self._send(401, {"error": "no auth"})
        c = db()
        r = c.execute("SELECT version,json FROM site_config WHERE site_id=?", (site_id,)).fetchone()
        dom = c.execute("SELECT domain FROM sites WHERE site_id=?", (site_id,)).fetchone()
        key = public_key_for(c, site_id)
        rech = resumen_rechazos(c, site_id); c.close()
        self._send(200, {"site_id": site_id, "version": r["version"], "domain": (dom["domain"] if dom else ""),
                         "config": json.loads(r["json"]), "publicKey": key,
                         # Para los dos avisos del panel: registros que rebotan
                         # (codigo mal pegado) y reglas por region sin borde.
                         "rechazos": rech, "borde": estado_borde()})

    def dash_site_save(self):
        u = self._user(); d = self._body(); site_id = d.get("site_id")
        if not u or not self._owns(u, site_id):
            return self._send(401, {"error": "no auth"})
        try:
            cfg = d["config"]
            assert isinstance(cfg, dict)
            cfg = limpia_config(cfg)
        except Exception:
            return self._send(400, {"error": "config invalida"})
        c = db()
        row = c.execute("SELECT version, json FROM site_config WHERE site_id=?", (site_id,)).fetchone()
        # El CSS a medida es la via mas facil de romper el banner de un cliente,
        # asi que solo el super lo escribe. A un admin no se le responde con un
        # error: se le conserva el que ya habia, de modo que pueda seguir
        # guardando el resto de la config sin pelearse con el formulario.
        if row and not self._es_super(u):
            try:
                previa = json.loads(row["json"])
            except Exception:
                previa = {}
            if cfg.get("customCss") != previa.get("customCss"):
                if "customCss" in previa:
                    cfg["customCss"] = previa["customCss"]
                else:
                    cfg.pop("customCss", None)
        # Huella de lo que el visitante ACEPTO: categorias y textos. Si cambia y
        # consentVersion no, quien ya decidio no vuelve a ver el banner nunca y
        # su consentimiento queda dado sobre una redaccion que ya no existe.
        # Aqui no se sube la version sola: eso volveria a preguntar a todo el
        # mundo sin que nadie lo haya pedido, y un retoque de una coma no lo
        # merece. Se avisa, y la decision es de quien publica.
        huella = huella_consentimiento(cfg)
        cambio_texto = False
        if row:
            try:
                previa = json.loads(row["json"])
                cambio_texto = (huella_consentimiento(previa) != huella and
                                previa.get("consentVersion") == cfg.get("consentVersion"))
            except Exception:
                cambio_texto = False
        # Lo que va DENTRO del codigo de instalacion (modo avanzado, reglas del
        # pre-bloqueador, version). Si cambia, el codigo pegado en el sitio
        # se queda viejo y hay que volver a copiarlo: hasta ahora nadie lo
        # decia y el modo avanzado se podia quedar a medias sin que se notara.
        codigo_cambiado = False
        if row:
            try:
                codigo_cambiado = huella_instalacion(json.loads(row["json"])) != huella_instalacion(cfg)
            except Exception:
                codigo_cambiado = False
        newv = (row["version"] if row else 0) + 1
        c.execute("UPDATE site_config SET version=?, json=?, updated_at=? WHERE site_id=?",
                  (newv, json.dumps(cfg), now(), site_id))
        c.commit(); c.close()
        self._send(200, {"ok": True, "version": newv,
                         "texto_cambiado": cambio_texto,
                         "codigo_cambiado": codigo_cambiado})

    def dash_preview_token(self, q):
        """El panel pide un enlace de vista previa firmado. Caduca en 4 horas."""
        u = self._user(); site_id = (q.get("site_id") or [""])[0]
        if not u or not self._owns(u, site_id):
            return self._send(401, {"error": "no auth"})
        self._send(200, {"token": token_preview(site_id), "horas": 4})

    def dash_site_delete(self):
        """Borra un sitio y todo lo que cuelga de el: config, claves, registros.
        Irreversible. El bundle instalado en ese dominio dejara de recibir config."""
        u = self._solo_super()
        if not u:
            return
        d = self._body(); site_id = d.get("site_id")
        c = db()
        c.execute("DELETE FROM consent_logs WHERE site_id=?", (site_id,))
        c.execute("DELETE FROM site_config  WHERE site_id=?", (site_id,))
        c.execute("DELETE FROM api_keys     WHERE site_id=?", (site_id,))
        c.execute("DELETE FROM site_owners  WHERE site_id=?", (site_id,))
        c.execute("DELETE FROM sites        WHERE site_id=?", (site_id,))
        c.commit(); c.close()
        self._send(200, {"ok": True, "site_id": site_id})

    def dash_site_domain(self):
        """Dominios autorizados a enviar consentimientos de este sitio.
        Varios, separados por coma. Vacio = no se valida el origen."""
        u = self._user(); d = self._body(); site_id = d.get("site_id")
        if not u or not self._owns(u, site_id):
            return self._send(401, {"error": "no auth"})
        dominios = ",".join(normaliza_dominios(d.get("domain")))
        c = db()
        c.execute("UPDATE sites SET domain=? WHERE site_id=?", (dominios, site_id))
        c.commit(); c.close()
        self._send(200, {"ok": True, "domain": dominios})

    def dash_password(self):
        u = self._user()
        if not u:
            return self._send(401, {"error": "no auth"})
        d = self._body()
        actual, nueva = d.get("actual", ""), d.get("nueva", "")
        if len(nueva) < 8:
            return self._send(400, {"error": "la contrasena nueva necesita 8 caracteres o mas"})
        c = db()
        r = c.execute("SELECT pw_hash,salt FROM users WHERE username=?", (u,)).fetchone()
        if not r or hash_pw(actual, r["salt"]) != r["pw_hash"]:
            c.close(); return self._send(401, {"error": "la contrasena actual no coincide"})
        salt = secrets.token_hex(16)
        c.execute("UPDATE users SET pw_hash=?, salt=? WHERE username=?", (hash_pw(nueva, salt), salt, u))
        # Cerrar las demas sesiones: si alguien tenia una cookie robada, deja de servir.
        ck = http.cookies.SimpleCookie(self.headers.get("Cookie", ""))
        actual_token = ck["dash"].value if "dash" in ck else ""
        c.execute("DELETE FROM sessions WHERE username=? AND token<>?", (u, actual_token))
        c.commit(); c.close()
        self._send(200, {"ok": True})

    def dash_site_logs(self, q):
        u = self._user(); site_id = (q.get("site_id") or [""])[0]
        if not u or not self._owns(u, site_id):
            return self._send(401, {"error": "no auth"})
        c = db()
        counts = {}
        for r in c.execute("SELECT choice,COUNT(*) n FROM consent_logs WHERE site_id=? GROUP BY choice", (site_id,)):
            counts[r["choice"] or "?"] = r["n"]
        rows = [dict(r) for r in c.execute(
            "SELECT consent_id,choice,categories,language,version_texto,ts,ip,gpc,"
            "region,modo,pagina,texto_hash,region_fuente FROM consent_logs "
            "WHERE site_id=? ORDER BY id DESC LIMIT 25", (site_id,))]
        total = c.execute("SELECT COUNT(*) n FROM consent_logs WHERE site_id=?", (site_id,)).fetchone()["n"]
        # Los textos que hay detras de los hashes que salen en esta pagina. Sin
        # esto la columna del hash seria una cadena sin sentido para quien mira.
        hashes = sorted(set(r["texto_hash"] for r in rows if r.get("texto_hash")))
        textos = {}
        if hashes:
            marcas = ",".join("?" * len(hashes))
            for r in c.execute(
                    "SELECT hash,texto,primera_vez,veces FROM textos_consentimiento "
                    "WHERE site_id=? AND hash IN (%s)" % marcas, [site_id] + hashes):
                textos[r["hash"]] = {"texto": r["texto"], "desde": r["primera_vez"],
                                     "veces": r["veces"]}
        c.close()
        self._send(200, {"counts": counts, "total": total, "rows": rows,
                         "textos": textos})

    def dash_instalacion(self, q):
        """Lee la pagina publicada y la compara con la config guardada. Para
        ver lo que el panel no puede ver: el codigo que de verdad esta pegado."""
        u = self._user(); site_id = (q.get("site_id") or [""])[0]
        if not u or not self._owns(u, site_id):
            return self._send(401, {"error": "no auth"})
        if not rate_ok("detect", ip_cliente(self)):
            return self._send(429, {"error": "demasiadas comprobaciones, espera un poco"})
        c = db()
        fila = c.execute("SELECT domain FROM sites WHERE site_id=?", (site_id,)).fetchone()
        r = c.execute("SELECT json FROM site_config WHERE site_id=?", (site_id,)).fetchone()
        c.close()
        dominios = [x.strip() for x in ((fila["domain"] if fila else "") or "").split(",") if x.strip()]
        url = (q.get("url") or [""])[0].strip() or (dominios[0] if dominios else "")
        if url and not re.match(r"^https?://", url, re.I):
            url = "https://" + url
        host = (urlparse(url).hostname or "").lower()
        # Solo paginas del propio sitio: esto no es un descargador general.
        if dominios and not any(host == d or host.endswith("." + d) for d in dominios):
            return self._send(400, {"error": "Esa direccion no es de los dominios autorizados de este sitio."})
        url, err = det_normaliza(url)
        if err:
            return self._send(400, {"error": err})
        try:
            html = det_baja(url, ua=UA_COMPROBAR)
        except Exception as e:
            det = str(e)[:120]
            return self._send(200, {"url": url, "resultados": [{"estado": "error",
                "texto": "No se pudo leer la pagina (%s). Si el sitio tiene proteccion contra bots, "
                         "compruebalo a mano." % det,
                "texto_en": "Could not read the page (%s). If the site has bot protection, "
                            "check it by hand." % det}]})
        cfg = json.loads(r["json"]) if r else {}
        self._send(200, {"url": url, "resultados": comprueba_instalacion(html, site_id, cfg)})

    def dash_site_logs_csv(self, q):
        """Todos los registros de un sitio en CSV, opcionalmente entre dos
        fechas (AAAA-MM-DD, ambas incluidas). El panel solo enseña los 25
        ultimos; para auditar o contar hace falta el historial entero."""
        u = self._user(); site_id = (q.get("site_id") or [""])[0]
        if not u or not self._owns(u, site_id):
            return self._send(401, {"error": "no auth"})
        desde = (q.get("desde") or [""])[0][:10]
        hasta = (q.get("hasta") or [""])[0][:10]
        sql = ("SELECT ts,choice,categories,gpc,region,modo,pagina,language,version_texto,"
               "texto_hash,consent_id,ip FROM consent_logs WHERE site_id=?")
        args = [site_id]
        if re.match(r"^\d{4}-\d{2}-\d{2}$", desde):
            sql += " AND ts>=?"; args.append(desde)
        if re.match(r"^\d{4}-\d{2}-\d{2}$", hasta):
            sql += " AND ts<?"; args.append(hasta + "T99")   # todo el dia "hasta"
        sql += " ORDER BY id"
        import csv, io
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["fecha_utc", "decision", "categorias_aceptadas", "categorias_json", "gpc",
                    "region", "regimen", "pagina", "idioma", "version", "texto_hash",
                    "consent_id", "ip"])

        def celda(v):
            v = "" if v is None else str(v)
            # Una celda que empieza por = + - @ la ejecuta Excel como formula.
            return ("'" + v) if v[:1] in ("=", "+", "-", "@") else v
        c = db()
        for r in c.execute(sql, args):
            try:
                cats = json.loads(r["categories"] or "null")
            except Exception:
                cats = None
            if isinstance(cats, dict):
                acept = ",".join(k for k, v in cats.items() if v)
            elif isinstance(cats, list):          # formato antiguo
                acept = ",".join(str(k) for k in cats)
            else:
                acept = ""
            w.writerow([celda(x) for x in (r["ts"], r["choice"], acept, r["categories"], r["gpc"],
                                           r["region"], r["modo"], r["pagina"], r["language"],
                                           r["version_texto"], r["texto_hash"], r["consent_id"],
                                           r["ip"])])
        c.close()
        nombre = "registros-%s%s.csv" % (re.sub(r"[^A-Za-z0-9_-]", "", site_id),
                                         ("-desde-" + desde) if desde else "")
        # BOM para que Excel abra las tildes bien.
        self._send(200, raw=("\ufeff" + buf.getvalue()).encode("utf-8"),
                   ctype="text/csv; charset=utf-8",
                   headers={"Content-Disposition": 'attachment; filename="%s"' % nombre,
                            "Cache-Control": "no-store"})

    # ---- Deteccion de cookies -------------------------------------------
    # El bundle manda lo que ve en document.cookie en el sitio real. No es una
    # lista de consentimiento: es inventario, por eso se guarda aparte y solo
    # se acumula (primera vez, ultima vez, cuantas veces).
    def api_aviso_instalacion(self):
        """El bundle avisa de algo que solo se ve en el HTML del cliente.

        Hoy solo de una cosa: que Google Tag Manager se carga antes que el
        bloque de consentimiento. Es la forma de la fuga de Costa Farms vista
        desde dentro, y no se puede detectar desde el panel porque alli la
        config es correcta; esta mal el ORDEN del HTML, que solo se ve en la
        pagina."""
        d = self._body()
        suave = isinstance(d, dict) and d.get("suave") is True
        if not rate_ok("aviso", ip_cliente(self)):
            return self._rechaza(429, {"error": "demasiadas peticiones"}, suave)
        site_id = d.get("site_id")
        key = self.headers.get("X-Api-Key")
        c = db()
        ok = c.execute("SELECT 1 FROM api_keys WHERE key=? AND site_id=? AND kind='public' "
                       "AND active=1", (key, site_id)).fetchone()
        if not ok:
            c.close(); return self._rechaza(401, {"error": "invalid site_id or api key"}, suave)
        tipo = str(d.get("tipo") or "")[:40]
        if tipo not in ("gtm_antes", "etiqueta_tarde"):
            c.close(); return self._rechaza(400, {"error": "tipo desconocido"}, suave)
        detalle = str(d.get("detalle") or "")[:300]
        pagina = str(d.get("page") or "")[:300].split("?")[0].split("#")[0]
        # Una fila por sitio y tipo: esto lo manda CADA visita de CADA
        # visitante, y lo que el cliente necesita saber es "pasa o no pasa",
        # no treinta mil filas identicas.
        c.execute("""CREATE TABLE IF NOT EXISTS avisos_instalacion(
            site_id TEXT, tipo TEXT, detalle TEXT, pagina TEXT,
            primera_vez TEXT, ultima_vez TEXT, veces INTEGER DEFAULT 0,
            visto INTEGER DEFAULT 0, PRIMARY KEY(site_id, tipo))""")
        # En que web se vio: un sitio puede tener varios dominios (el real, una
        # vista previa de Vercel...) y el aviso no decia cual tenia el fallo.
        _columna_host_avisos(c)
        host = host_de(self.headers.get("Origin") or self.headers.get("Referer")) or ""
        t = now()
        c.execute("INSERT OR IGNORE INTO avisos_instalacion"
                  "(site_id,tipo,detalle,pagina,primera_vez,ultima_vez,veces,visto)"
                  " VALUES(?,?,?,?,?,?,0,0)", (site_id, tipo, detalle, pagina, t, t))
        c.execute("UPDATE avisos_instalacion SET ultima_vez=?, veces=veces+1, "
                  "detalle=?, pagina=?, host=? WHERE site_id=? AND tipo=?",
                  (t, detalle, pagina, host[:200], site_id, tipo))
        c.commit(); c.close()
        self._send(200, {"ok": True})

    def api_cookies(self):
        data = self._body()
        suave = isinstance(data, dict) and data.get("suave") is True
        if not rate_ok("cookies", ip_cliente(self)):
            return self._rechaza(429, {"error": "demasiadas peticiones"}, suave)
        site_id = data.get("site_id")
        key = self.headers.get("X-Api-Key")
        c = db()
        valid = c.execute("SELECT 1 FROM api_keys WHERE key=? AND site_id=? AND kind='public' AND active=1",
                          (key, site_id)).fetchone()
        if not valid:
            c.close(); return self._rechaza(401, {"error": "invalid site_id or api key"}, suave)
        row = c.execute("SELECT domain FROM sites WHERE site_id=?", (site_id,)).fetchone()
        origen = host_de(self.headers.get("Origin") or self.headers.get("Referer"))
        propio = host_de("http://" + (self.headers.get("Host") or ""))
        if not origen_permitido(origen, propio, row["domain"] if row else ""):
            c.close(); return self._rechaza(403, {"error": "origen no autorizado para este site_id"}, suave)

        vistas = data.get("cookies") or []
        if not isinstance(vistas, list):
            c.close(); return self._rechaza(400, {"error": "cookies debe ser una lista"}, suave)
        # La cookie del propio banner no se inventaria: la ponemos nosotros, es
        # esencial por definicion y no hay nada que decidir sobre ella.
        propia = cookie_propia(c, site_id)
        fase = str(data.get("phase") or "")[:20]
        primera = bool(data.get("primera"))   # primera pasada de ESTA visita
        # Dos nombres de la misma familia en una sola peticion
        # (_hjSessionUser_3312 y _hjSessionUser_9981) colapsan al mismo nombre y
        # subian el contador de visitas dos veces. Se cuenta una por nombre ya
        # agrupado y por peticion.
        contadas = set()
        ts = now()
        nuevas = 0
        for item in vistas[:200]:                      # tope defensivo por peticion
            nombre = (item.get("name") if isinstance(item, dict) else item) or ""
            nombre = str(nombre).strip()[:120]
            if not nombre or (propia and nombre == propia):
                continue
            dominio = ""; kind = "cookie"; party = "first"; page = ""; autor = ""
            fases = ""; ho = 0
            if isinstance(item, dict):
                dominio = str(item.get("domain") or "")[:120]
                kind = str(item.get("kind") or "cookie")[:20]
                party = "third" if str(item.get("party") or "") == "third" else "first"
                page = str(item.get("page") or "")[:200]
                autor = str(item.get("autor") or "")[:200]
                f = item.get("fases")
                if isinstance(f, list):
                    fases = ",".join(str(x)[:12] for x in f[:6])[:80]
                ho = 1 if item.get("httpOnly") else 0
            if kind not in ("cookie", "localStorage", "sessionStorage", "host"):
                kind = "cookie"
            if es_de_extension(nombre):
                continue                      # extension del navegador, no del sitio
            if es_ruido(nombre):
                continue                      # ni del sitio ni del visitante
            # Las cookies numeradas se cuentan juntas: una fila _gd en vez de
            # treinta y ocho _gd1770000000 que son la misma cookie. Los hosts
            # no, que son dominios y no nombres de cookie.
            if kind != "host":
                nombre = familia_de(nombre)
            ya = c.execute("SELECT hits FROM cookies_found WHERE site_id=? AND name=?",
                           (site_id, nombre)).fetchone()
            if ya:
                # El autor solo se rellena, nunca se pisa con vacio: una visita
                # normal del bundle no lo trae y borraria lo que vio el escaner.
                if autor:
                    c.execute("UPDATE cookies_found SET last_seen=?, hits=hits+1, autor=? "
                              "WHERE site_id=? AND name=?", (ts, autor, site_id, nombre))
                else:
                    c.execute("UPDATE cookies_found SET last_seen=?, hits=hits+1 "
                              "WHERE site_id=? AND name=?", (ts, site_id, nombre))
                # Igual que el autor: solo se rellena, nunca se pisa con vacio.
                if fases:
                    c.execute("UPDATE cookies_found SET fases=? WHERE site_id=? AND name=?",
                              (fases, site_id, nombre))
                if ho:
                    c.execute("UPDATE cookies_found SET httponly=1 WHERE site_id=? AND name=?",
                              (site_id, nombre))
                if primera and nombre not in contadas:
                    contadas.add(nombre)
                    c.execute("UPDATE cookies_found SET sesiones=COALESCE(sesiones,1)+1 "
                              "WHERE site_id=? AND name=?", (site_id, nombre))
                # Que lo haya visto el escaner se graba aunque la fila ya
                # existiera: es lo que distingue un hallazgo de una barrida
                # deliberada por varias paginas de uno traido por un visitante
                # suelto, y abajo decide si se propone o se retiene.
                if fase == "escaner":
                    c.execute("UPDATE cookies_found SET phase='escaner' "
                              "WHERE site_id=? AND name=?", (site_id, nombre))
            else:
                c.execute("INSERT INTO cookies_found(site_id,name,first_seen,last_seen,hits,"
                          "sample_domain,phase,status,category,note,kind,party,page,autor,"
                          "fases,httponly,sesiones) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (site_id, nombre, ts, ts, 1, dominio, fase, "nueva", "", "",
                           kind, party, page, autor, fases, ho, 1))
                contadas.add(nombre)
                nuevas += 1
        c.commit(); c.close()
        self._send(200, {"ok": True, "nuevas": nuevas})

    def dash_site_cookies(self, q):
        u = self._user(); site_id = (q.get("site_id") or [""])[0]
        if not u or not self._owns(u, site_id):
            return self._send(401, {"error": "no auth"})
        c = db()
        # El nombre de la cookie propia depende del namespace del sitio, asi que
        # se calcula igual que lo hace el bundle en vez de adivinarlo por prefijo.
        propia = cookie_propia(c, site_id)
        fila_sitio = c.execute("SELECT domain FROM sites WHERE site_id=?", (site_id,)).fetchone()
        dom_propio = ((fila_sitio["domain"] if fila_sitio else "") or "").split(",")[0].strip()
        filas = []
        for r in c.execute("SELECT name,first_seen,last_seen,hits,sample_domain,phase,status,"
                           "category,note,kind,party,page,autor,fases,httponly,sesiones FROM cookies_found "
                           "WHERE site_id=? ORDER BY "
                           "CASE status WHEN 'nueva' THEN 0 ELSE 1 END, name", (site_id,)):
            d = dict(r)
            # "frio" significa que se vio sin que nadie hubiera consentido. Es
            # lo primero que mira una auditoria externa, asi que viaja aparte y
            # no enterrado en una cadena.
            d["sin_permiso"] = "frio" in (d.get("fases") or "")
            if propia and d["name"] == propia:
                continue                      # es nuestra: ni se lista ni se pregunta
            # Un host de terceros no es una cookie: su nombre es un dominio, y
            # el catalogo de cookies no sabe nada de el. Va por su propia via.
            if d.get("kind") == "host":
                sug, empresa, expl = clasificar_host(d["name"])
                # Un dominio que ha visto UNA sola visita no se propone todavia.
                # Casi siempre es la extension de ese visitante, un video que
                # alguien incrusto una vez o un experimento de marketing que ya
                # no esta. Se sigue listando (hace falta verlo), pero sin
                # sugerencia: proponer el bloqueo de algo visto una vez es
                # exactamente la lista inflada de la que se quejaba el informe.
                # El escaner no cuenta como "una visita suelta": recorre varias
                # paginas a proposito. Lo que vio el se propone sin esperar.
                visto_poco = ((d.get("sesiones") or 1) < 2
                              and (d.get("phase") or "") != "escaner")
                d["visto_una_vez"] = visto_poco
                if visto_poco:
                    sug = ""
                    expl = ((expl + " ") if expl else "") + \
                           "Visto en una sola visita: confirma que es del sitio antes de bloquearlo."
                d["sugerida"] = sug or ""
                d["explicacion"] = expl or ""
                # El dominio SI esta identificado en whotracks.me: es el nombre
                # completo el que coincide, no un prefijo.
                d["base"] = "hosts" if sug else ""
                d["cmp"] = ""
                d["provider"] = empresa or ""
                d["provider_domain"] = d["name"]
                filas.append(d)
                continue
            sug, expl, base = clasificar_cookie(d["name"], d.get("autor"), dom_propio,
                                                d.get("sample_domain") or "",
                                                bool(d.get("httponly")))
            d["sugerida"] = sug or ""
            d["explicacion"] = expl or ""
            d["base"] = base or ""
            # Quien la pone. Si hay proveedor conocido, es de un tercero aunque
            # la cookie viva en el dominio del cliente.
            d["cmp"] = cmp_de(d["name"]) or ""
            prov, pdom = proveedor_de(d["name"])
            d["provider"] = prov or ""
            d["provider_domain"] = pdom or ""
            if prov and d.get("kind", "cookie") != "host":
                d["party"] = "third"
            filas.append(d)
        c.close()
        pend = len([f for f in filas if f["status"] == "nueva"])
        self._send(200, {"rows": filas, "total": len(filas), "pendientes": pend})

    def dash_scan_pedir(self):
        """El panel encola un escaneo. No lo ejecuta: eso es del worker."""
        u = self._user(); d = self._body(); site_id = d.get("site_id")
        if not u or not self._owns(u, site_id):
            return self._send(401, {"error": "no auth"})
        c = db()
        fila = c.execute("SELECT domain FROM sites WHERE site_id=?", (site_id,)).fetchone()
        if not fila:
            c.close(); return self._send(404, {"error": "ese sitio no existe"})
        url = con_esquema(d.get("url"))
        if not url:
            dom = ((fila["domain"] if fila else "") or "").split(",")[0].strip()
            if not dom:
                c.close()
                return self._send(400, {"error": "este sitio no tiene dominio configurado; "
                                                 "ponlo en Instalar o pasa una url"})
            url = dom if dom.startswith("http") else "https://" + dom
        # Si ya hay uno esperando o corriendo, no se encola otro: dos escaneos
        # del mismo sitio a la vez solo gastan el doble.
        abierto = c.execute("SELECT id,estado FROM scan_jobs WHERE site_id=? AND "
                            "estado IN ('pendiente','corriendo') ORDER BY id DESC LIMIT 1",
                            (site_id,)).fetchone()
        if abierto:
            c.close()
            return self._send(200, {"ok": True, "id": abierto["id"],
                                    "estado": abierto["estado"], "ya_estaba": True})
        paginas = max(1, min(40, int(d.get("paginas") or 8)))
        cur = c.execute("INSERT INTO scan_jobs(site_id,url,paginas,estado,pedido,quien) "
                        "VALUES(?,?,?,?,?,?)",
                        (site_id, url[:300], paginas, "pendiente", now(), u))
        c.commit(); jid = cur.lastrowid; c.close()
        self._send(200, {"ok": True, "id": jid, "estado": "pendiente", "url": url})

    def dash_rechazos_ignorar(self):
        """Ignora (o deja de ignorar, con "deshacer": true) un origen de
        rechazos de un sitio. Solo cambia lo que muestra el panel."""
        u = self._user(); d = self._body() or {}; site_id = d.get("site_id")
        if not u or not self._owns(u, site_id):
            return self._send(401, {"error": "no auth"})
        motivo = str(d.get("motivo") or "")[:20]
        origen = str(d.get("origen") or "")[:120]
        if motivo not in ("clave", "dominio", "formato"):
            return self._send(400, {"error": "motivo no valido"})
        c = db()
        if d.get("deshacer"):
            c.execute("DELETE FROM rechazos_ignorados WHERE site_id=? AND motivo=? AND origen=?",
                      (site_id, motivo, origen))
        else:
            c.execute("INSERT OR REPLACE INTO rechazos_ignorados(site_id,motivo,origen,quien,ts) "
                      "VALUES(?,?,?,?,?)", (site_id, motivo, origen, str(u)[:80], now()))
        c.commit()
        r = resumen_rechazos(c, site_id); c.close()
        self._send(200, {"ok": True, "rechazos": r})

    def dash_scan_cancelar(self):
        """Cancela los escaneos abiertos (en cola o corriendo) de un sitio.

        Sin esto, un escaneo pedido cuando no habia worker se quedaba en cola
        para siempre, y como el panel no deja pedir otro mientras haya uno
        abierto, el sitio no se podia volver a escanear. Tambien sirve para
        parar uno que se esta llevando demasiado tiempo.

        El token se cambia y no se borra: "terminar" acepta token NULL (los
        trabajos viejos no tenian), asi que un worker que llegara tarde con el
        resultado lo volveria a marcar como hecho. Con un token que no es el
        suyo, "terminar" lo ignora y "sigo" le contesta vivo=False: el worker
        deja de gastar un navegador en un trabajo que ya nadie quiere."""
        u = self._user(); d = self._body() or {}; site_id = d.get("site_id")
        if not u or not self._owns(u, site_id):
            return self._send(401, {"error": "no auth"})
        c = db()
        cur = c.execute("UPDATE scan_jobs SET estado='cancelado', terminado=?, token=?, "
                        "resumen=? WHERE site_id=? AND estado IN ('pendiente','corriendo')",
                        (now(), "cancelado-" + secrets.token_hex(8),
                         ("cancelado por " + str(u))[:400], site_id))
        c.commit(); c.close()
        self._send(200, {"ok": True, "cancelados": cur.rowcount})

    def dash_scan_estado(self, q):
        u = self._user(); site_id = (q.get("site_id") or [""])[0]
        if not u or not self._owns(u, site_id):
            return self._send(401, {"error": "no auth"})
        c = db()
        filas = [dict(r) for r in c.execute(
            "SELECT id,url,paginas,estado,pedido,tomado,terminado,resumen,quien,"
            "(informe IS NOT NULL AND informe <> '') AS tiene_informe "
            "FROM scan_jobs WHERE site_id=? ORDER BY id DESC LIMIT 5", (site_id,))]
        c.close()
        self._send(200, {"rows": filas, "worker": bool(SCANNER_KEY)})

    def dash_scan_informe(self, q):
        """El informe de un escaneo, aparte del estado.

        Va por su propia peticion porque el estado se sondea cada pocos
        segundos y el informe pesa: mandarlo en cada vuelta serian cientos de
        KB para nada."""
        u = self._user(); site_id = (q.get("site_id") or [""])[0]
        if not u or not self._owns(u, site_id):
            return self._send(401, {"error": "no auth"})
        jid = (q.get("id") or [""])[0]
        c = db()
        if jid:
            fila = c.execute("SELECT informe,url,terminado FROM scan_jobs "
                             "WHERE id=? AND site_id=?", (jid, site_id)).fetchone()
        else:
            fila = c.execute("SELECT informe,url,terminado FROM scan_jobs "
                             "WHERE site_id=? AND informe IS NOT NULL AND informe <> '' "
                             "ORDER BY id DESC LIMIT 1", (site_id,)).fetchone()
        c.close()
        if not fila or not fila["informe"]:
            return self._send(404, {"error": "ese escaneo no tiene informe"})
        self._send(200, {"informe": fila["informe"], "url": fila["url"],
                         "terminado": fila["terminado"]})

    def dash_avisos(self, q):
        """Los avisos de P6. Lo que alimenta la campana del panel."""
        u = self._user(); site_id = (q.get("site_id") or [""])[0]
        if not u or not self._owns(u, site_id):
            return self._send(401, {"error": "no auth"})
        c = db()
        filas = [dict(r) for r in c.execute(
            # El escaneo mas reciente primero, y dentro de cada escaneo lo
            # grave antes que lo menor. Con ORDER BY id DESC a secas salia al
            # reves dentro de cada tanda: lo primero que se leia era la linea
            # de menos peso.
            "SELECT id,tipo,host,titulo,detalle,gravedad,cuando,visto,job_id "
            "FROM avisos WHERE site_id=? ORDER BY job_id DESC, "
            "CASE gravedad WHEN 'alta' THEN 0 WHEN 'media' THEN 1 ELSE 2 END, id "
            "LIMIT 60", (site_id,))]
        sin_ver = c.execute("SELECT COUNT(*) n FROM avisos WHERE site_id=? AND visto=0",
                            (site_id,)).fetchone()["n"]
        # Los de instalacion van en la MISMA campana: para el cliente es un
        # problema del sitio, igual que los del escaner, y repartirlos en dos
        # sitios distintos es garantizar que uno de los dos no se mire.
        c.execute("""CREATE TABLE IF NOT EXISTS avisos_instalacion(
            site_id TEXT, tipo TEXT, detalle TEXT, pagina TEXT,
            primera_vez TEXT, ultima_vez TEXT, veces INTEGER DEFAULT 0,
            visto INTEGER DEFAULT 0, PRIMARY KEY(site_id, tipo))""")
        _columna_host_avisos(c)
        inst = [dict(r) for r in c.execute(
            "SELECT tipo,detalle,pagina,host,primera_vez,ultima_vez,veces,visto "
            "FROM avisos_instalacion WHERE site_id=?", (site_id,))]
        sin_ver += len([x for x in inst if not x["visto"]])
        v = c.execute("SELECT * FROM vigilancia WHERE site_id=?", (site_id,)).fetchone()
        c.close()
        self._send(200, {"rows": filas, "instalacion": inst, "sin_ver": sin_ver,
                         "vigilancia": dict(v) if v else
                         {"activa": 0, "dias": 7, "url": "", "paginas": 8,
                          "ultimo": None}})

    def dash_avisos_visto(self):
        """Marcar leido. Sin id, todos los del sitio."""
        u = self._user(); d = self._body(); site_id = d.get("site_id")
        if not u or not self._owns(u, site_id):
            return self._send(401, {"error": "no auth"})
        c = db()
        if d.get("id"):
            c.execute("UPDATE avisos SET visto=1 WHERE id=? AND site_id=?",
                      (d.get("id"), site_id))
        else:
            c.execute("UPDATE avisos SET visto=1 WHERE site_id=?", (site_id,))
            # "Marcar todo" incluye los de instalacion, que salen en la misma
            # campana: si no, el numerito nunca bajaria a cero y la campana
            # dejaria de significar nada.
            try:
                c.execute("UPDATE avisos_instalacion SET visto=1 WHERE site_id=?",
                          (site_id,))
            except sqlite3.OperationalError:
                pass          # la tabla se crea al primer aviso; antes no existe
        c.commit(); c.close()
        self._send(200, {"ok": True})

    def dash_vigilancia(self):
        """Encender o apagar la vigilancia de un sitio y cada cuanto mira."""
        u = self._user(); d = self._body(); site_id = d.get("site_id")
        if not u or not self._owns(u, site_id):
            return self._send(401, {"error": "no auth"})
        activa = 1 if d.get("activa") else 0
        dias = max(1, min(30, int(d.get("dias") or 7)))
        paginas = max(1, min(40, int(d.get("paginas") or 8)))
        url = con_esquema(str(d.get("url") or ""))[:300]
        c = db()
        antes = c.execute("SELECT activa FROM vigilancia WHERE site_id=?",
                          (site_id,)).fetchone()
        c.execute("INSERT INTO vigilancia(site_id,activa,dias,url,paginas) "
                  "VALUES(?,?,?,?,?) ON CONFLICT(site_id) DO UPDATE SET "
                  "activa=excluded.activa, dias=excluded.dias, url=excluded.url, "
                  "paginas=excluded.paginas", (site_id, activa, dias, url, paginas))
        # Al ENCENDERLA, el primer escaneo toca ya. Dos razones: hace falta una
        # foto de partida para poder comparar la siguiente, y quien enciende una
        # vigilancia espera que empiece a vigilar, no dentro de una semana.
        # Solo en la transicion: cambiar los dias de 7 a 3 no vuelve a disparar.
        arranca = activa and not (antes and antes["activa"])
        if arranca:
            c.execute("UPDATE vigilancia SET ultimo=NULL WHERE site_id=?", (site_id,))
        c.commit(); c.close()
        self._send(200, {"ok": True, "activa": activa, "dias": dias,
                         "arranca_ya": bool(arranca)})

    def api_scan_cola(self):
        """El worker pide trabajo y reporta. Va por clave compartida, no por
        login: no hay persona detras."""
        if not SCANNER_KEY:
            return self._send(404, {"error": "not found"})
        if self.headers.get("X-Scanner-Key") != SCANNER_KEY:
            return self._send(401, {"error": "clave de worker invalida"})
        d = self._body() or {}
        accion = d.get("accion")
        c = db()
        if accion == "tomar":
            # P6. El reloj de la vigilancia va aqui, en el unico momento en el
            # que hay alguien preguntando si hay trabajo.
            encola_vigilancia(c)
            # Un trabajo que lleva demasiado "corriendo" es un worker que
            # murio: si no se recupera, el sitio se queda sin poder escanear
            # nunca mas, porque el panel bloquea el boton mientras haya uno
            # abierto. Se devuelve a la cola una sola vez.
            limite = (datetime.datetime.now(datetime.timezone.utc)
                      - datetime.timedelta(minutes=MINUTOS_MUERTO)).isoformat().replace("+00:00", "Z")
            c.execute("UPDATE scan_jobs SET estado='pendiente', tomado=NULL, "
                      "resumen='el worker anterior no respondio; reintentado' "
                      "WHERE estado='corriendo' AND tomado IS NOT NULL AND tomado < ?",
                      (limite,))
            fila = c.execute("SELECT id,site_id,url,paginas FROM scan_jobs "
                             "WHERE estado='pendiente' ORDER BY id LIMIT 1").fetchone()
            if not fila:
                c.commit(); c.close(); return self._send(200, {"job": None})
            # El UPDATE lleva la condicion dentro a proposito: si dos workers
            # piden a la vez, SQLite serializa las escrituras y solo uno ve
            # estado='pendiente'. Sin esa condicion los dos se llevaban el
            # mismo trabajo y escaneaban el sitio dos veces (probado: cinco).
            token = secrets.token_hex(8)
            cur = c.execute("UPDATE scan_jobs SET estado='corriendo', tomado=?, token=? "
                            "WHERE id=? AND estado='pendiente'",
                            (now(), token, fila["id"]))
            if not cur.rowcount:
                c.commit(); c.close(); return self._send(200, {"job": None})
            # El worker necesita la clave publica del sitio para poder enviar
            # los hallazgos por el mismo endpoint que usa el bundle.
            k = c.execute("SELECT key FROM api_keys WHERE site_id=? AND kind='public' "
                          "AND active=1 LIMIT 1", (fila["site_id"],)).fetchone()
            c.commit()
            job = dict(fila); job["api_key"] = k["key"] if k else ""
            job["token"] = token
            c.close(); return self._send(200, {"job": job})
        if accion == "sigo":
            # Latido. Un sitio grande tarda mas que MINUTOS_MUERTO (40 paginas
            # por tres escenarios pasan de una hora), y sin esto el backend lo
            # daba por muerto estando vivo: lo re-encolaba, otro worker lo
            # cogia y el sitio se escaneaba dos veces a la vez. El latido es
            # lo que distingue "lento" de "muerto", que no es lo mismo.
            cur = c.execute("UPDATE scan_jobs SET tomado=? WHERE id=? AND token=? "
                            "AND estado='corriendo'",
                            (now(), d.get("id"), d.get("token") or ""))
            c.commit(); c.close()
            # vivo=False: el trabajo ya no es suyo, que pare en vez de seguir
            # gastando un navegador para nada.
            return self._send(200, {"vivo": bool(cur.rowcount)})
        if accion == "terminar":
            jid = d.get("id")
            # La cola es un historial, no un archivo: con un escaneo al mes por
            # sitio no crece, pero con escaneos programados si. Se dejan los 20
            # ultimos de cada sitio, contando cuantos hay mas nuevos que cada
            # uno. Con subconsulta y LIMIT no sale: SQLite no la correlaciona
            # como uno espera y borraba de mas (probado: dejaba 15 de 20).
            c.execute("DELETE FROM scan_jobs WHERE id IN (SELECT a.id FROM scan_jobs a "
                      "WHERE (SELECT COUNT(*) FROM scan_jobs b "
                      "       WHERE b.site_id=a.site_id AND b.id>a.id) >= 20)")
            # Solo lo cierra quien lo tiene. Un worker al que se dio por muerto
            # puede reaparecer cuando el trabajo ya es de otro: sin esta
            # condicion lo marcaba "hecho", el panel desbloqueaba el boton y se
            # podia pedir un tercer escaneo mientras el segundo seguia vivo.
            # La foto (P6). De un muro no se guarda: compararla con la del
            # sitio de verdad daria un aviso por cada dominio, dos veces (el
            # dia del muro "han desaparecido todos" y al dia siguiente "han
            # vuelto todos"). Un escaneo murado no es una foto del sitio.
            foto = d.get("datos")
            # Ni un muro ni un escaneo al que le falto un escenario sirven como
            # foto comparable: lo que no se pudo mirar sale como ausente, y la
            # comparacion lo lee como "ha desaparecido". De ahi venian los
            # avisos en pareja (hoy desaparecen veinte dominios, manana vuelven).
            if not isinstance(foto, dict) or foto.get("muro") or foto.get("parcial"):
                foto = None
            cur = c.execute("UPDATE scan_jobs SET estado=?, terminado=?, resumen=?, "
                            "informe=?, datos=? WHERE id=? AND (token=? OR token IS NULL) "
                            "AND estado <> 'cancelado'",
                            (str(d.get("estado") or "hecho")[:20], now(),
                             str(d.get("resumen") or "")[:400],
                             str(d.get("informe") or "")[:120000],
                             json.dumps(foto) if foto else None, jid,
                             d.get("token") or ""))
            nuevos = 0
            if cur.rowcount and foto:
                fila = c.execute("SELECT site_id FROM scan_jobs WHERE id=?",
                                 (jid,)).fetchone()
                if fila:
                    nuevos = genera_avisos(c, fila["site_id"], int(jid), foto)
            c.commit(); c.close()
            return self._send(200, {"ok": bool(cur.rowcount),
                                    "ignorado": not cur.rowcount,
                                    "avisos": nuevos})
        c.close(); self._send(400, {"error": "accion desconocida"})

    def dash_cookies_classify(self):
        u = self._user(); d = self._body(); site_id = d.get("site_id")
        if not u or not self._owns(u, site_id):
            return self._send(401, {"error": "no auth"})
        cambios = d.get("items") or []
        if not isinstance(cambios, list):
            return self._send(400, {"error": "items debe ser una lista"})
        c = db()
        for it in cambios:
            if not isinstance(it, dict):
                continue
            nombre = str(it.get("name") or "").strip()
            if not nombre:
                continue
            categoria = str(it.get("category") or "")[:60]
            estado = str(it.get("status") or "")[:20]
            if estado not in ("nueva", "asignada", "ignorada"):
                estado = "asignada" if categoria else "nueva"
            c.execute("UPDATE cookies_found SET category=?, status=? WHERE site_id=? AND name=?",
                      (categoria, estado, site_id, nombre))
            if estado == "asignada" and categoria:
                aprende(c, site_id, nombre, categoria)
        c.commit(); c.close()
        self._send(200, {"ok": True, "actualizadas": len(cambios)})

    # Vuelca las cookies ya clasificadas a cookiePatterns de la config, creando
    # una version nueva. Las esenciales no se anaden: no se deben borrar nunca.
    def dash_cookies_apply(self):
        u = self._user(); d = self._body(); site_id = d.get("site_id")
        if not u or not self._owns(u, site_id):
            return self._send(401, {"error": "no auth"})
        c = db()
        fila = c.execute("SELECT version,json FROM site_config WHERE site_id=?", (site_id,)).fetchone()
        if not fila:
            c.close(); return self._send(404, {"error": "sitio sin config"})
        cfg = json.loads(fila["json"])
        ids_validos = set(x.get("id") for x in (cfg.get("categories") or []) if isinstance(x, dict))

        # Normalizamos la lista a objetos para poder completarla. El formato
        # antiguo era una cadena suelta ("_ga"), sin categoria, y esos patrones
        # solo se borraban si se denegaba la analitica.
        patrones = []
        for p in (cfg.get("cookiePatterns") or []):
            if isinstance(p, dict):
                patrones.append(dict(p))
            else:
                patrones.append({"match": str(p)})

        anadidas, completadas, cubiertas = [], [], []
        # kind='host' fuera: son dominios de terceros, no nombres de cookie.
        # Metidos en cookiePatterns no casarian nunca con nada y solo
        # ensuciarian la lista; su sitio es autoBlock, via dash_hosts_apply.
        for r in c.execute("SELECT name,category FROM cookies_found WHERE site_id=? "
                           "AND status='asignada' AND COALESCE(kind,'cookie')<>'host'",
                           (site_id,)):
            nombre, categoria = r["name"], r["category"]
            # Sin categoria, marcada como esencial, o categoria que ya no existe: no se toca.
            if not categoria or categoria == "esencial" or categoria not in ids_validos:
                continue

            exacto = next((p for p in patrones if p.get("match") == nombre), None)
            if exacto is not None:
                # Existe pero le falta la categoria: la clasificacion la completa.
                # Si ya tiene una puesta a mano, se respeta.
                if not exacto.get("category"):
                    exacto["category"] = categoria
                    completadas.append(nombre)
                continue

            # Un patron mas corto que ya cubre este nombre ("__hs" cubre "__hstc").
            # Anadir el nombre completo no aportaria nada y alargaria la lista.
            prefijo = next((p for p in patrones
                            if p.get("match") and nombre.startswith(p["match"])), None)
            if prefijo is not None:
                if not prefijo.get("category"):
                    prefijo["category"] = categoria
                    completadas.append(prefijo["match"])
                cubiertas.append(nombre)
                continue

            patrones.append({"match": nombre, "category": categoria})
            anadidas.append(nombre)

        cfg["cookiePatterns"] = patrones
        ver = fila["version"] + 1
        c.execute("UPDATE site_config SET version=?, json=?, updated_at=? WHERE site_id=?",
                  (ver, json.dumps(cfg), now(), site_id))
        c.commit(); c.close()
        self._send(200, {"ok": True, "version": ver, "anadidas": anadidas,
                         "completadas": completadas, "cubiertas": cubiertas})

    # Vuelca a autoBlock los hosts de terceros que alguien ya clasifico en el
    # panel. Gemelo de dash_cookies_apply, pero para dominios.
    #
    # Nada entra aqui solo: solo las filas con status='asignada', que es lo
    # que deja un humano al aprobarlas. La propuesta automatica se queda en
    # 'nueva' y no llega a la config. Es la decision que ya tomaste para el
    # escaner, aplicada tambien a esto.
    def dash_hosts_apply(self):
        u = self._user(); d = self._body(); site_id = d.get("site_id")
        if not u or not self._owns(u, site_id):
            return self._send(401, {"error": "no auth"})
        c = db()
        fila = c.execute("SELECT version,json FROM site_config WHERE site_id=?", (site_id,)).fetchone()
        if not fila:
            c.close(); return self._send(404, {"error": "sitio sin config"})
        cfg = json.loads(fila["json"])
        ids_validos = set(x.get("id") for x in (cfg.get("categories") or []) if isinstance(x, dict))

        reglas = []
        for r in (cfg.get("autoBlock") or []):
            if isinstance(r, dict) and r.get("match"):
                reglas.append(dict(r))
            elif isinstance(r, str) and r:
                reglas.append({"match": r})

        propio = (c.execute("SELECT domain FROM sites WHERE site_id=?", (site_id,)).fetchone() or {})
        propio = (propio["domain"] if propio else "") or ""
        propio = propio.strip().lower().lstrip(".")

        anadidos, cubiertos, saltados, sin_categoria = [], [], [], []
        for r in c.execute("SELECT name,category FROM cookies_found WHERE site_id=? "
                           "AND status='asignada' AND kind='host'", (site_id,)):
            host = (r["name"] or "").strip().lower().strip(".")
            categoria = r["category"]
            if not host:
                continue
            # Categoria vacia, o de un sitio distinto: la sugerencia viene en el
            # vocabulario del catalogo ("marketing"), y este sitio puede no
            # tener esa categoria. Se informa en vez de saltarlo en silencio,
            # que es como se cuelan las cosas que parecen hechas y no lo estan.
            if not categoria or categoria not in ids_validos:
                sin_categoria.append(host)
                continue
            # Nunca el dominio del propio cliente: el bundle ya se niega a
            # bloquearlo, pero una regla asi en la config confunde al leerla.
            if propio and (host == propio or host.endswith("." + propio)):
                saltados.append(host); continue

            # Una regla mas corta que ya cubre este host: el bundle compara por
            # sufijo, asi que "doubleclick.net" ya alcanza a "stats.g.doubleclick.net".
            partes = host.split(".")
            sufijos = {".".join(partes[i:]) for i in range(len(partes) - 1)}
            cubre = next((x for x in reglas if x.get("match", "").lower().lstrip("*.") in sufijos), None)
            if cubre is not None:
                cubiertos.append(host); continue

            reglas.append({"match": host, "category": categoria})
            anadidos.append(host)

        cfg["autoBlock"] = reglas
        ver = fila["version"] + 1
        c.execute("UPDATE site_config SET version=?, json=?, updated_at=? WHERE site_id=?",
                  (ver, json.dumps(cfg), now(), site_id))
        c.commit(); c.close()
        self._send(200, {"ok": True, "version": ver, "anadidos": anadidos,
                         "cubiertos": cubiertos, "saltados": saltados,
                         "sin_categoria": sin_categoria})

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    init_db()
    print("Base de datos: %s" % DB)
    print("Backend Fase 3 en http://localhost:%d" % PORT)
    print("Dashboard: http://localhost:%d/dashboard" % PORT)
    print("Sitio demo: http://localhost:%d/sitio-demo.html" % PORT)
    print("Ctrl+C para parar.\n")
    ThreadingHTTPServer(("", PORT), H).serve_forever()