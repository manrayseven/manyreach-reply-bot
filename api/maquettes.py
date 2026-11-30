"""Point d'échange avec le PC qui fabrique les maquettes (Rudy, 30/11).

Le PC (Outils refonte/maquettes-auto.mjs) n'a pas les accès de la base du
tableau de bord, et n'a pas à les avoir. Il passe par ici :

  GET  /api/maquettes            -> {"a_faire": [...], "toutes": [...]}
  POST /api/maquettes  {"email": ..., "champs": {...}}  -> fiche mise à jour
  POST /api/maquettes  {"battement": {...}}             -> « le PC est allumé »

Chaque requête est signée : en-têtes X-Horodatage (secondes) et X-Signature =
HMAC-SHA256(MANYREACH_API_KEY, "maquettes|<horodatage>|<corps>"). La clé
ManyReach est déjà connue des deux côtés ; elle ne circule jamais.
Le PC ne peut écrire que les champs de fabrication : il ne peut ni envoyer, ni
marquer « envoyée » (voir src/maquettes.CHAMPS_PC).
"""
from http.server import BaseHTTPRequestHandler
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import maquettes  # noqa: E402


def _secret() -> str:
    return (os.environ.get("MANYREACH_API_KEY") or "").strip()


class handler(BaseHTTPRequestHandler):
    def _autorise(self, corps: str) -> bool:
        return maquettes.signature_valide(
            _secret(),
            self.headers.get("X-Horodatage", ""),
            corps,
            self.headers.get("X-Signature", ""),
        )

    def do_GET(self):
        if not self._autorise(""):
            self._json(401, {"ok": False, "erreur": "signature"})
            return
        fiches = maquettes.toutes()
        self._json(200, {"ok": True, "a_faire": maquettes.a_fabriquer(fiches), "toutes": fiches})

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        corps = self.rfile.read(n).decode("utf-8") if n else ""
        if not self._autorise(corps):
            self._json(401, {"ok": False, "erreur": "signature"})
            return
        try:
            d = json.loads(corps or "{}")
        except json.JSONDecodeError:
            self._json(400, {"ok": False, "erreur": "json"})
            return
        if isinstance(d.get("battement"), dict):
            maquettes.battement(d["battement"])
            self._json(200, {"ok": True})
            return
        em = str(d.get("email") or "").strip().lower()
        if not em or not isinstance(d.get("champs"), dict):
            self._json(400, {"ok": False, "erreur": "email et champs requis"})
            return
        f = maquettes.maj(em, d["champs"], depuis_pc=True)
        self._json(200 if f else 404, {"ok": bool(f), "fiche": f})

    def _json(self, status: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)
