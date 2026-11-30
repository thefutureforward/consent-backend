# Pruebas de release

Cada error que ya arreglamos (las rondas 1 a 5 y los 13 del reporte) tiene aqui
una prueba que lo vigila, para que no vuelva sin que nadie se entere. Cada
prueba dice en su docstring que error cubre.

| Archivo | Que mira | Navegador | Tiempo |
|---|---|---|---|
| `test_backend.py` | Pais del visitante y CONSENT_BORDE, clasificacion de cookies, marcas de tiempo | no | < 1 s |
| `test_api.py` | /api/config, /api/consent, registros rechazados, cuentas, append-only, cola del escaner | no | < 1 s |
| `test_smoke.py` | Corre `smoke-test-fase3.py` contra el servidor de las pruebas | no | ~1 s |
| `test_build.py` | `consent-banner.js` y `dist/` salen de `core.js` tal cual (byte a byte) | no (node) | < 1 s |
| `test_banner.py` | El banner real en Chromium: nada sale antes de aceptar, titulo CPRA, enlace flotante, marcadores, avisos en consola, fugas | si | ~2 min |
| `test_panel.py` | El panel: todas las pestanas sin errores, ingles sin restos en espanol, avisos de rechazos y borde, horas locales, comodines en ambar | si | ~2 min |
| `test_escaner.py` | El escaner contra un sitio local: hecho, error, parcial | si | ~1.5 min |

Todo corre contra un backend de verdad levantado en un puerto libre, con una
base de datos temporal (nunca toca `backend.db`). La red hacia terceros
(Google, Facebook, YouTube...) no sale: se responde desde la prueba y se anota.

## Correrlas en local

```bash
pip install -r tests/requirements.txt
python -m playwright install chromium        # una vez

python -m pytest -m "not navegador"          # las rapidas, segundos
python -m pytest                             # todas, unos 6 minutos
python -m pytest tests/test_banner.py -k cpra   # una sola
```

`test_build.py` necesita las dependencias del paquete y se salta si no estan:

```bash
cd packages/forward-consent && npm ci && cd ../..
python -m pytest tests/test_build.py
```

Si falla, es que se toco `core.js` sin reconstruir. Se arregla con:

```bash
cd packages/forward-consent && BACKEND_DIR=../.. npm run build
```

## En GitHub

`.github/workflows/pruebas.yml` corre las tres tandas (backend en Python 3.11 y
3.13, bundle, navegador) en cada PR y push a `main` o `dev`, en cada tag `v*` y a
mano desde Actions.

Para que de verdad frenen un paso a produccion: Settings > Branches > regla para
`main` > "Require status checks to pass before merging", y marca
**Backend y API**, **Bundle al dia con core.js** y **Banner, panel y escaner en
Chromium**. Desde ahi, un PR de `dev` a `main` con algo roto no se puede fusionar,
y Railway no despliega nada que no haya pasado.

## Cuando una prueba falla

1. Lee el docstring de la prueba: dice que error vigila y por que importa.
2. Si el cambio fue a proposito (por ejemplo, un texto nuevo), actualiza la
   prueba en el mismo PR y dilo en la descripcion.
3. Si no, es una regresion: arreglala antes de fusionar.

Una excepcion conocida y pendiente de decidir esta escrita en
`test_api.py::test_registro_de_consentimientos_append_only`: borrar un sitio
borra sus registros de consentimiento.

## Anadir una prueba

Los fixtures estan en `conftest.py`: `crear_sitio`, `api`, `admin`, `abrir(emulador)`
para el banner, `panel(lang)` para el panel y `codigo_install(site_id)` para el
codigo tal como lo copia un cliente. Marca con `@pytest.mark.navegador` lo que
abra Chromium.
