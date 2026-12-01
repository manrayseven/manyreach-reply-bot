# -*- coding: utf-8 -*-
"""Rapport des mises en relation : un vrai fichier PDF (Rudy, 01/12).

    « Le bouton "rapport complet" ne permet pas de download le pdf. »

Le bouton ouvrait la fenêtre d'impression du navigateur ; rien ne se
téléchargeait. Le serveur fabrique maintenant le fichier.

Lance sans pytest :  python tests/test_rapport_pdf.py
"""
from __future__ import annotations

import io
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "api"))
sys.path.insert(0, str(ROOT / "tests"))
os.environ.setdefault("ANTHROPIC_API_KEY", "fake-for-test")

from src import rapport_pdf  # noqa: E402

NOW = datetime(2026, 12, 1, 11, 0, tzinfo=timezone.utc)
CLIENT = {"id": "cli2", "name": "Client d'Éssai"}


def _fiches(n=6):
    return [{
        "at": (NOW - timedelta(days=9 * i)).isoformat(), "client_id": "cli2", "email": f"p{i}@exemple.fr",
        "company": f"Société n°{i} &amp; Fils", "detail": "Événementiel, Lyon",
        "contact": "Directrice - tél 06 00 00 00 00", "campaign": "Séminaires — RH",
        "message": "Oui.",
        "history": [
            {"who": "Vous", "when": "12/11", "text": "Bonjour,\nSeriez-vous ouverte à en parler ?"},
            {"who": "Vous", "when": "15/11", "text": "Bonjour,\nSeriez-vous ouverte à en parler ?"},
            {"who": "Prospect", "when": "16/11", "text": "Oui 😊 — budget ≈ 3 000 €, cœur de l’année."},
        ],
    } for i in range(n)]


def test_c_est_un_pdf_meme_sans_fiche():
    b = rapport_pdf.pdf_mises_en_relation(CLIENT, [], maintenant=NOW)
    assert b[:5] == b"%PDF-" and len(b) > 1000


def test_pdf_complet_avec_accents_et_emojis():
    b = rapport_pdf.pdf_mises_en_relation(CLIENT, _fiches(), maintenant=NOW)
    assert b[:5] == b"%PDF-" and b.rstrip().endswith(b"%%EOF")


def test_nom_de_fichier_sans_caractere_piege():
    assert rapport_pdf.nom_fichier(CLIENT, NOW) == "Mises-en-relation-Client-d-Essai-2026-12-01.pdf"


def test_texte_nettoye_et_relances_identiques_dedoublonnees():
    assert rapport_pdf._propre("Oui 😊 — c&eacute;l&egrave;bre\u200b") == "Oui — célèbre"
    conv = rapport_pdf._conversation(_fiches(1)[0])
    assert [h["who"] for h in conv] == ["Vous", "Prospect"]


def test_le_tableau_de_bord_sert_le_fichier_en_telechargement():
    import index
    from test_render_smoke import _fake_kv

    fake = _fake_kv([])
    fake.handoff_records = lambda *a, **k: _fiches()
    vrai = index.kvstore
    index.kvstore = fake
    try:
        class _H(index.handler):
            def __init__(self):  # pas de socket
                self.wfile, self.codes, self.entetes = io.BytesIO(), [], {}

            def send_response(self, c, *_):
                self.codes.append(c)

            def send_header(self, k, v):
                self.entetes[k] = v

            def end_headers(self):
                pass

        h = _H()
        h._rapport_pdf("cli2")
        assert h.codes == [200], h.codes
        assert h.entetes["Content-Type"] == "application/pdf"
        assert h.entetes["Content-Disposition"].startswith('attachment; filename="Mises-en-relation-Deuxieme-Espace-')
        assert h.wfile.getvalue()[:5] == b"%PDF-"
        h2 = _H()
        h2._rapport_pdf("inconnu")
        assert h2.codes == [404]
    finally:
        index.kvstore = vrai


def test_le_rapport_affiche_propose_le_telechargement():
    import index
    from test_render_smoke import _fake_kv

    acts = [{"at": NOW.isoformat(), "from": "(rapport)", "subject": "🤝 Mises en relation — Deuxieme Espace",
             "intent": "handoff_report", "status": "6", "reply": "",
             "response": index._handoff_report_html({"id": "cli2", "name": "Deuxieme Espace"}, _fiches()),
             "client_id": "cli2"}]
    vrai = index.kvstore
    index.kvstore = _fake_kv(acts)
    try:
        page = index._render()
    finally:
        index.kvstore = vrai
    assert "rapport_pdf=cli2" in page and "⬇ Télécharger le PDF" in page
    assert "🖨 Imprimer" in page


def test_le_rapport_n_est_plus_stocke_dans_le_journal_mais_reconstruit():
    """01/12 : pour 49 fiches, l'écriture du rapport entier dans le journal
    échouait en silence, et la carte n'apparaissait jamais."""
    import index
    from test_render_smoke import _fake_kv

    src = (ROOT / "api" / "index.py").read_text(encoding="utf-8")
    i = src.index('"intent": "handoff_report",')
    assert '"response": "",' in src[i:i + 900]
    assert '"response": _handoff_report_html(client, recs)' not in src

    acts = [{"at": NOW.isoformat(), "from": "(rapport)", "subject": "🤝 Mises en relation — Deuxieme Espace",
             "intent": "handoff_report", "status": "6", "reply": "", "response": "", "client_id": "cli2"}]
    fake = _fake_kv(acts)
    fake.handoff_records = lambda *a, **k: _fiches()
    vrai = index.kvstore
    index.kvstore = fake
    try:
        page = index._render()
    finally:
        index.kvstore = vrai
    assert 'id="reportHtml"' in page and "6 prospect(s) transmis" in page
    assert "rapport_pdf=cli2" in page


if __name__ == "__main__":
    from tests._runner import main as _main
    _main(globals())
