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


class _Quota(Exception):
    status = 429


def test_quota_depasse_le_clic_attend_puis_pose_le_statut():
    """22/12 : une désinscription refusée parce que le robot avait vidé la minute."""
    c = _Client()
    refus = [2]

    def update(pid, **k):
        if refus[0]:
            refus[0] -= 1
            raise _Quota("429")
        c.poses.append((pid, k))

    c.update_prospect = update
    attentes, t = [], [0.0]

    def dormir(s):
        attentes.append(s)
        t[0] += s

    sm._patienter(c.update_prospect, 7, sending_status="Unsub", sending_active=False,
                  dormir=dormir, horloge=lambda: t[0])
    assert c.poses == [(7, {"sending_status": "Unsub", "sending_active": False})]
    assert len(attentes) == 2


def test_quota_toujours_plein_au_bout_de_la_patience_l_erreur_remonte():
    t = [0.0]

    def toujours():
        raise _Quota("429")

    def dormir(s):
        t[0] += s

    try:
        sm._patienter(toujours, dormir=dormir, horloge=lambda: t[0])
    except _Quota:
        assert t[0] <= sm.PATIENCE_S
    else:
        raise AssertionError("l'erreur aurait dû remonter")


def test_une_autre_erreur_ne_fait_pas_attendre():
    attentes = []

    def casse():
        raise RuntimeError("404")

    try:
        sm._patienter(casse, dormir=attentes.append)
    except RuntimeError:
        assert attentes == []
