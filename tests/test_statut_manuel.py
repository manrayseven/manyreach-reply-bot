"""Boutons « Not interested » et « Unsubscribe » des fiches du tableau de bord (21/12/2026)."""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import non_captes as nc  # noqa: E402
from src import statut_manuel as sm  # noqa: E402


class _Client:
    """ManyReach factice : un prospect, et le relevé de ce qu'on lui fait."""

    def __init__(self, statut="Neutral", connu=True):
        self.p = SimpleNamespace(prospect_id=7, email="prospect@exemple.fr", sending_status=statut)
        self.connu, self.poses, self.etiquettes = connu, [], []

    def get_prospect(self, pid):
        if not self.connu or pid != 7:
            raise RuntimeError("404")
        return self.p

    def find_prospect_by_email(self, email):
        return self.p if self.connu and email == self.p.email else None

    def update_prospect(self, pid, **k):
        self.poses.append((pid, k))

    def ensure_tag(self, titre):
        return 1

    def add_prospect_tag(self, pid, tag):
        self.etiquettes.append((pid, tag))


def test_not_interested_pose_le_statut_et_coupe_la_sequence():
    c = _Client()
    ligne = sm.poser(c, "NotInterested", "Prospect@Exemple.fr")
    assert c.poses == [(7, {"sending_status": "NotInterested", "sending_active": False})]
    assert "Not interested" in ligne


def test_unsubscribe_pose_unsub_meme_sur_un_client_gagne():
    c = _Client(statut="Won")
    sm.poser(c, "Unsub", "", "7")
    assert c.poses == [(7, {"sending_status": "Unsub", "sending_active": False})]


def test_not_interested_ne_touche_pas_un_statut_pilote_par_rudy():
    for statut in ("Won", "MeetingBooked", "MeetingCompleted"):
        c = _Client(statut=statut)
        ligne = sm.poser(c, "NotInterested", "prospect@exemple.fr")
        assert c.poses == [] and statut in ligne


def test_prospect_introuvable_ou_bouton_inconnu_la_fiche_reste():
    for appel in (lambda: sm.poser(_Client(connu=False), "Unsub", "prospect@exemple.fr"),
                  lambda: sm.poser(_Client(), "Interested", "prospect@exemple.fr")):
        try:
            appel()
        except ValueError:
            continue
        raise AssertionError("aurait dû refuser")


def test_la_fiche_montre_les_deux_boutons_et_plus_la_reponse_auto():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "api"))
    import index
    from tests.test_render_smoke import _fake_kv

    now = datetime.now(timezone.utc)
    f = nc.nettoyer({"id": "<m1@exemple.fr>", "de": "prospect@exemple.fr", "boite": "boite@exemple.com",
                     "sujet": "Re: bonjour", "texte": "pouvez-vous me rappeler ?",
                     "recu_le": (now - timedelta(hours=4)).isoformat()}, now)
    vrai = index.kvstore
    index.kvstore = _fake_kv([nc.entree(f, now)])
    try:
        page = index._render()
    finally:
        index.kvstore = vrai
    bloc = page[page.index("Reçu hors ManyReach"):]
    assert 'name="statut" value="NotInterested"' in bloc
    assert 'name="statut" value="Unsub"' in bloc
    assert 'name="action" value="statut_prospect"' in bloc
    assert 'value="ai_close"' not in page and "🤖 Réponse auto</button>" not in page
    assert "statut_prospect:1" in page  # la fiche part d'un clic, comme avec la croix


def test_la_rangee_a_une_case_par_bouton():
    """La croix est tombée à la ligne le 21/12 : sept boutons pour six cases."""
    import re
    idx = (Path(__file__).resolve().parents[1] / "api" / "index.py").read_text(encoding="utf-8")
    i = idx.index('<div class="alert-actions">')
    rangee = idx[i:idx.index('<div class="alert-msg">', i)]
    cases = rangee.count('<div class="act') + 2  # {statut_btns} : deux cases dans une variable
    grille = re.search(r"\.alert-actions\{\{display:grid;grid-template-columns:([^;]+);", idx).group(1)
    assert len(re.findall(r"minmax\([^)]*\)|\d+px", grille)) == cases == 7
