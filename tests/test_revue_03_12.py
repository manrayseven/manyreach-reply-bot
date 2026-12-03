"""Agenda des relances promises : trois défauts relevés par la revue du 02/12.

1. Un client Won recevait sa relance programmée : le test lisait
   `confirmedStatus`, absent de la fiche (le statut est dans `sendingStatus`).
2. Une panne de lecture de la fiche le jour dû supprimait la relance promise.
3. Étiquettes illisibles = relance « très long terme » envoyée quand même.
Plus : une entrée d'espace client lue avec la clé du compte principal.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.actions import suivi_par_rudy  # noqa: E402
from src.manyreach import ManyReachClient, Prospect  # noqa: E402

RUN_BUMPS = (ROOT / "scripts" / "run_bumps.py").read_text(encoding="utf-8")


def _agenda() -> str:
    debut = RUN_BUMPS.index("for rdv in a_voir:")
    fin = RUN_BUMPS.index("if n_annulees:", debut)
    return RUN_BUMPS[debut:fin]


def _client(titres=None, erreur=False) -> ManyReachClient:
    mr = ManyReachClient.__new__(ManyReachClient)

    def _titres(_pid):
        if erreur:
            raise RuntimeError("panne")
        return titres or []

    mr.prospect_tag_titles = _titres  # type: ignore[method-assign]
    return mr


def test_etiquette_tres_long_terme_trois_reponses():
    assert _client(["Très long terme"]).est_tres_long_terme(1) is True
    assert _client(["chaud"]).est_tres_long_terme(1) is False
    assert _client(erreur=True).est_tres_long_terme(1) is None


def test_etiquettes_illisibles_n_envoient_rien():
    bloc = _agenda()
    assert "_tlt is None" in bloc
    # Cadence par stade : seul un « non » franc laisse passer la relance.
    assert "est_tres_long_terme(prospect.prospect_id) is not False" in RUN_BUMPS


def test_un_client_won_ne_recoit_pas_sa_relance_programmee():
    bloc = _agenda()
    assert '.get("confirmedStatus")' not in bloc
    assert "suivi_par_rudy(prospect)" in bloc
    # Le statut d'une vraie fiche Won arrive dans `sendingStatus`.
    won = Prospect.from_api({"prospectId": 1, "sendingStatus": "Won"})
    assert won.sending_status == "Won" and suivi_par_rudy(won)
    assert not suivi_par_rudy(SimpleNamespace(sending_status="Interested"))


def test_une_panne_de_lecture_garde_la_relance():
    bloc = _agenda()
    lecture = bloc[bloc.index("prospect = mr.get_prospect"):bloc.index("if not prospect:")]
    assert "prospect = None" not in lecture.split("except", 1)[1]
    assert lecture.count("continue") >= 2


def test_une_entree_d_espace_n_est_pas_lue_avec_la_cle_principale():
    bloc = _agenda()
    saut = bloc.index('if rdv.get("espace"):')
    assert saut < bloc.index("mr.get_prospect")
    assert re.search(r'if rdv\.get\("espace"\):\s*\n\s*continue', bloc)
