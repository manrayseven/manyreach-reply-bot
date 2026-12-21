"""Dépôt des e-mails de prospects arrivés hors ManyReach (Rudy, 18/12/2026).

POST /api/non_captes {"fiches": [...]} -> {"ok": true, "deposees": n}
POST /api/non_captes {"retirer": [adresses]} -> {"ok": true, "retirees": n}
En-têtes X-Horodatage et X-Signature (voir src/non_captes.signature).
Le PC ne peut que déposer : chaque e-mail nouveau devient une alerte du tableau de bord.
"""
from http.server import BaseHTTPRequestHandler
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import kvstore, non_captes  # noqa: E402

TAILLE_MAX = 1_000_000


class handler(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        if n <= 0 or n > TAILLE_MAX:
            self._json(413, {"ok": False, "erreur": "taille"})
            return
        corps = self.rfile.read(n).decode("utf-8", "replace")
        if not non_captes.signature_valide(
                (os.environ.get("MANYREACH_API_KEY") or "").strip(),
                self.headers.get("X-Horodatage", ""), corps,
                self.headers.get("X-Signature", "")):
            self._json(401, {"ok": False, "erreur": "signature"})
            return
        if not kvstore.kv_available():
            self._json(503, {"ok": False, "erreur": "base indisponible"})
            return
        try:
            demande = json.loads(corps)
            fiches, a_retirer = demande.get("fiches"), demande.get("retirer")
        except (json.JSONDecodeError, AttributeError):
            fiches = a_retirer = None
        # Le PC peut aussi refermer ses propres dépôts : {"retirer": [adresses]}.
        if isinstance(a_retirer, list) and fiches is None:
            self._json(200, {"ok": True, "retirees": non_captes.retirer(a_retirer)})
            return
        if not isinstance(fiches, list):
            self._json(400, {"ok": False, "erreur": "fiches requises"})
            return
        self._json(200, {"ok": True, "deposees": non_captes.deposer(fiches)})

    def _json(self, status: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)
