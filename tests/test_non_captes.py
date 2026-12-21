"""E-mails de prospects arrivés hors ManyReach, déposés dans le tableau de bord (18/12/2026)."""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import non_captes as nc  # noqa: E402

T = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)


class _KV:
    def __init__(self):
        self.faits, self.alertes = set(), []

    def _cmd(self, c, cle, *a):
        if c == "SADD":
            neuf = a[0] not in self.faits
            self.faits.add(a[0])
            return 1 if neuf else 0

    def log_action(self, e):
        self.alertes.append(e)


def _fiche(**k):
    return {"id": "<m1@exemple.fr>", "de": "Prospect@Exemple.fr", "boite": "boite@exemple.com",
            "sujet": "Nouvelle question", "texte": "Bonjour, pouvez-vous me rappeler ?",
            "recu_le": (T - timedelta(hours=5)).isoformat(), "client_id": "", **k}


def _avec_kv(monkey=None):
    kv = _KV()
    nc._kv = lambda: kv
    return kv


def test_signature_propre_a_ce_depot():
    from src import validations
    s = nc.signature("cle", "1797500000", "{}")
    assert nc.signature_valide("cle", "1797500000", "{}", s,
                               maintenant=datetime.fromtimestamp(1797500010, timezone.utc))
    # Une signature du dépôt des validations ne vaut pas ici.
    assert not nc.signature_valide("cle", "1797500000", "{}",
                                   validations.signature("cle", "1797500000", "{}"),
                                   maintenant=datetime.fromtimestamp(1797500010, timezone.utc))
    assert not nc.signature_valide("cle", "1797500000", "{}", s,
                                   maintenant=datetime.fromtimestamp(1797509999, timezone.utc))
    assert not nc.signature_valide("", "1797500000", "{}", s)


def test_une_alerte_par_email_une_seule_fois():
    kv = _avec_kv()
    assert nc.deposer([_fiche()], T) == 1
    assert nc.deposer([_fiche()], T) == 0
    assert len(kv.alertes) == 1
    a = kv.alertes[0]
    assert a["from"] == "prospect@exemple.fr" and a["prospect_email"] == "prospect@exemple.fr"
    assert "ALERTE" in a["status"] and "hors ManyReach" in a["status"] and "18/12" in a["status"]
    assert a["reply"].startswith("Bonjour") and a["message_id"] == "" and a["replied"] is False
    assert a["intent"] == "ask_more_info" and a["client_id"] is None
    # Sans campagne : le tableau de bord propose alors la réponse sur place.
    assert not a.get("campaign_id")


def test_alerte_reconnue_par_le_journal():
    from src import kvstore
    assert kvstore._is_alert_entry(nc.entree(nc.nettoyer(_fiche(), T), T))


def test_rgpd_et_espace():
    kv = _avec_kv()
    nc.deposer([_fiche(id="m2", legal=True, client_id="laeris")], T)
    assert kv.alertes[0]["intent"] == "legal_request" and kv.alertes[0]["client_id"] == "laeris"


def test_fiches_inutilisables_ecartees():
    kv = _avec_kv()
    vieux = (T - timedelta(days=20)).isoformat()
    assert nc.deposer([_fiche(id=""), _fiche(id="m3", de="pas-une-adresse"),
                       _fiche(id="m4", recu_le="hier"), _fiche(id="m5", recu_le=vieux),
                       "texte", None], T) == 0
    assert kv.alertes == []


def test_texte_borne():
    f = nc.nettoyer(_fiche(texte="x" * 9000), T)
    assert len(f["texte"]) == 4000


def test_l_alerte_s_affiche_avec_son_champ_de_reponse():
    """Rendu réel du tableau de bord : l'e-mail hors ManyReach y est, avec son
    texte et le champ pour répondre sur place (pas seulement un lien)."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "api"))
    import index
    from tests.test_render_smoke import _fake_kv

    now = datetime.now(timezone.utc)
    f = nc.nettoyer(_fiche(recu_le=(now - timedelta(hours=4)).isoformat()), now)
    fake = _fake_kv([nc.entree(f, now)])
    vrai = index.kvstore
    index.kvstore = fake
    try:
        page = index._render()
    finally:
        index.kvstore = vrai
    assert "prospect@exemple.fr" in page
    assert "Reçu hors ManyReach" in page
    assert "pouvez-vous me rappeler" in page
    bloc = page[page.index("Reçu hors ManyReach"):]
    bloc = bloc[:bloc.index('<div class="alert-row">') if '<div class="alert-row">' in bloc else len(bloc)]
    assert 'name="action" value="reply_manyreach"' in bloc
    assert 'name="prospect_email" value="prospect@exemple.fr"' in bloc


def test_le_pc_referme_ses_depots_et_rien_d_autre():
    class _KV2:
        def __init__(self):
            self.fermees = []

        def recent_alerts(self):
            return [{"at": "t1", "from": "Prospect@Exemple.fr", "hors_manyreach": True},
                    {"at": "t2", "from": "prospect@exemple.fr"},  # alerte du robot : intouchée
                    {"at": "t3", "from": "autre@exemple.fr", "hors_manyreach": True}]

        def dismiss_alert(self, i):
            self.fermees.append(i)

    kv, vrai = _KV2(), nc._kv
    nc._kv = lambda: kv
    try:
        assert nc.retirer(["PROSPECT@exemple.fr", ""]) == 1
        assert nc.retirer([]) == 0
    finally:
        nc._kv = vrai
    assert kv.fermees == ["t1|prospect@exemple.fr"]
