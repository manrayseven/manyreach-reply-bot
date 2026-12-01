# -*- coding: utf-8 -*-
"""Le tableau de bord se met à jour tout seul (Rudy, 01/12).

    « concernant les réponses remontées dans le dashboard, corrige ça,
      faut vraiment que ça fonctionne toujours »

Un onglet ouvert à 13 h affichait encore à 20 h les alertes de 13 h : dix-sept
réponses remontées entre-temps restaient invisibles tant qu'on ne rechargeait
pas. La page interroge maintenant le serveur chaque minute.

Lance sans pytest :  python tests/test_page_a_jour.py
"""
from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "api"))
sys.path.insert(0, str(ROOT / "tests"))
os.environ.setdefault("ANTHROPIC_API_KEY", "fake-for-test")

IDX = (ROOT / "api" / "index.py").read_text(encoding="utf-8")


def _appel(alertes, depuis):
    import index
    from test_render_smoke import _fake_kv

    fake = _fake_kv([])
    fake.ALERTS_KEY = "bot:alerts"
    fake._cmd = lambda *a: [json.dumps(x) for x in alertes] if a[0] == "LRANGE" else None
    vrai = index.kvstore
    index.kvstore = fake
    try:
        class _H(index.handler):
            def __init__(self):
                self.wfile, self.codes, self.entetes = io.BytesIO(), [], {}

            def send_response(self, c, *_):
                self.codes.append(c)

            def send_header(self, k, v):
                self.entetes[k] = v

            def end_headers(self):
                pass

        h = _H()
        h._etat(depuis)
        return h.codes, json.loads(h.wfile.getvalue())
    finally:
        index.kvstore = vrai


def test_compte_les_reponses_remontees_depuis_l_affichage():
    alertes = [
        {"at": "2026-12-01T18:45:00+00:00", "from": "c@x.fr"},
        {"at": "2026-12-01T18:45:00+00:00", "from": "c@x.fr"},   # doublon : une seule
        {"at": "2026-12-01T14:10:00+00:00", "from": "b@x.fr"},
        {"at": "2026-12-01T11:52:00+00:00", "from": "a@x.fr"},
    ]
    codes, j = _appel(alertes, "2026-12-01T12:00:00+00:00")
    assert codes == [200] and j == {"nouvelles": 2, "dernier": "2026-12-01T18:45:00+00:00"}, j
    assert _appel(alertes, "2026-12-01T19:00:00+00:00")[1]["nouvelles"] == 0


def test_une_base_muette_ne_casse_rien():
    codes, j = _appel([], "2026-12-01T12:00:00+00:00")
    assert codes == [200] and j["nouvelles"] == 0


def test_la_page_interroge_le_serveur_et_ne_recharge_jamais_pendant_une_saisie():
    assert "etat=1&depuis=" in IDX and "setInterval(verifier, 60000)" in IDX
    assert "var RENDU = '{_rendu_iso}';" in IDX
    assert "inactif && !enSaisie()) recharger();" in IDX
    assert 'id="majBandeau"' in IDX and 'id="majEtat"' in IDX


def test_le_rendu_porte_son_heure():
    import index
    from test_render_smoke import _fake_kv

    vrai = index.kvstore
    index.kvstore = _fake_kv([])
    try:
        page = index._render()
    finally:
        index.kvstore = vrai
    import re
    assert re.search(r"var RENDU = '20\d\d-\d\d-\d\dT[\d:.]+\+00:00';", page)


if __name__ == "__main__":
    from tests._runner import main as _main
    _main(globals())
