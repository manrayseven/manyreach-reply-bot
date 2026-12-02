"""Revue du 02/12 : défauts qui pouvaient envoyer ou effacer à tort.

Lance sans pytest :  python tests/test_revue_02_12.py
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT, ROOT / "api", ROOT / "scripts"):
    sys.path.insert(0, str(_p))
os.environ.setdefault("ANTHROPIC_API_KEY", "fake-for-test")

from src import kvstore, maquettes  # noqa: E402
from src.actions import plan_actions  # noqa: E402
from src.fixed_replies import quick_classification  # noqa: E402

BOT = (ROOT / "scripts" / "run_bot.py").read_text(encoding="utf-8")


def _avec_base(poster, fn):
    """Exécute fn avec une base simulée au niveau du réseau."""
    vrais = kvstore._URL, kvstore._TOKEN, kvstore.httpx
    kvstore._URL, kvstore._TOKEN = "http://base.test", "x"
    kvstore.httpx = SimpleNamespace(post=poster)
    try:
        return fn()
    finally:
        kvstore._URL, kvstore._TOKEN, kvstore.httpx = vrais


def _rep(result):
    return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"result": result})


def test_une_lecture_ratee_n_efface_jamais_les_comptes():
    ecrits = []

    def poster(_url, json=None, **_k):
        if json[0] == "GET":
            raise TimeoutError("coupure")
        ecrits.append(json)
        return _rep("OK")

    def scenario():
        assert kvstore.get_clients() == []
        kvstore.set_clients([{"id": "defaut"}])
        assert kvstore.get_settings_overrides() == {}
        kvstore.set_settings_overrides({"sending": {}})
        assert kvstore.illisible(kvstore.CLIENTS_KEY)

    _avec_base(poster, scenario)
    assert ecrits == [], ecrits


def test_une_base_vraiment_vide_se_remplit_toujours():
    ecrits = []

    def poster(_url, json=None, **_k):
        if json[0] == "GET":
            return _rep(None)
        ecrits.append(json)
        return _rep("OK")

    def scenario():
        assert kvstore.get_clients() == []
        kvstore.set_clients([{"id": "defaut"}])

    _avec_base(poster, scenario)
    assert len(ecrits) == 1 and ecrits[0][1] == kvstore.CLIENTS_KEY


def _plan(statut, intent):
    return plan_actions(
        reply=SimpleNamespace(from_email="p@x.fr", message_id="m1"),
        prospect=SimpleNamespace(prospect_id=1, email="p@x.fr",
                                 sending_status=statut, raw={}),
        classification=quick_classification(intent, "texte"), draft=None)


def test_un_client_gagne_garde_son_statut():
    for statut in ("Won", "MeetingBooked", "MeetingCompleted"):
        for intent in ("interested_warm", "ask_more_info", "not_interested_polite"):
            kinds = [a.kind for a in _plan(statut, intent).actions]
            assert "update_prospect" not in kinds, (statut, intent)
    # Une demande d'arrêt passe toujours, et les autres statuts bougent comme avant.
    assert "update_prospect" in [a.kind for a in _plan("Won", "unsubscribe").actions]
    assert "update_prospect" in [a.kind for a in _plan("Neutral", "interested_warm").actions]


def test_fil_illisible_aucun_envoi_et_pas_marque_traite():
    i = BOT.index("                if fil_illisible:")
    assert BOT.index("if classification.intent in ALERT_ONLY:") < i < BOT.index("draft = fixed_draft(")
    bloc = BOT[i:BOT.index("return", i)]
    assert "_mark_done" not in bloc


def test_stop_passe_avant_le_calendrier_partage():
    i = BOT.index("if (classification.prospect_offers_calendar")
    assert '"unsubscribe", "hostile"' in BOT[i:i + 200]


class _Client:
    def __init__(self, statut, boum=False):
        self.statut, self.boum, self.envois = statut, boum, []

    def get_prospect(self, _pid):
        return SimpleNamespace(sending_status=self.statut)

    def get_prospect_thread(self, _pid):
        return [SimpleNamespace(type="Reply", message_id="r1", body="ok",
                                created_at=datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc))]

    def send_reply(self, mid, body):
        if self.boum:
            raise RuntimeError("boîte déconnectée")
        self.envois.append(mid)


FICHE = {"email": "p@x.fr", "prospect_id": 1, "etat": "prete", "lien": "https://wp/m.html",
         "demandee_le": "2026-11-30T09:40:00+00:00"}
MERCREDI = datetime(2026, 12, 2, 8, 5, tzinfo=timezone.utc)


def test_maquette_jamais_envoyee_a_un_desinscrit():
    notes: dict = {}
    cli = _Client("Unsub")
    r = maquettes.traiter(dict(FICHE), cli, maintenant=MERCREDI,
                          ecrire=lambda _em, ch: notes.update(ch))
    assert r == "désinscrit" and not cli.envois and notes["etat"] == "annulee"


def test_un_envoi_de_maquette_qui_echoue_ne_bloque_pas_le_robot():
    notes: dict = {}
    r = maquettes.traiter(dict(FICHE), _Client("Interested", boum=True), maintenant=MERCREDI,
                          ecrire=lambda _em, ch: notes.update(ch))
    assert r == "échec envoi"
    fiche = {**FICHE, **notes}
    assert maquettes.dues_possibles([fiche], MERCREDI + timedelta(minutes=5)) == []
    assert maquettes.dues_possibles([fiche], MERCREDI + timedelta(minutes=31)) == [fiche]


if __name__ == "__main__":
    from tests._runner import main as _main
    _main(globals())
