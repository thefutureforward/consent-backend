# -*- coding: utf-8 -*-
"""Lo que el escaner pide con urllib (sin navegador). Rapida."""
import http.server
import threading
import urllib.request

import pytest

from conftest import _puerto_libre

escanear = pytest.importorskip("escanear")


def test_el_worker_no_se_presenta_como_python_urllib():
    """optward.com esta detras de Cloudflare, que corta con 403 (error 1010)
    el User-Agent de serie "Python-urllib/3.x". Con el, el worker en Railway
    solo decia "no se pudo pedir trabajo: HTTP Error 403" y no escaneaba."""
    vistos = []

    class Mira(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            vistos.append(self.headers.get("User-Agent", ""))
            self.send_response(200); self.end_headers(); self.wfile.write(b"{}")

        def log_message(self, *a):
            pass

    puerto = _puerto_libre()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", puerto), Mira)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        req = urllib.request.Request("http://127.0.0.1:%d/api/scan/cola" % puerto, b"{}",
                                     {"Content-Type": "application/json", "X-Scanner-Key": "x"})
        urllib.request.urlopen(req, timeout=10).read()
    finally:
        srv.shutdown()
    assert vistos and "Python-urllib" not in vistos[0]
    assert vistos[0] == escanear.USER_AGENT
