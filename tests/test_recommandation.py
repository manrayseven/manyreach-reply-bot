"""Contact recommandé : une absence qui passe la main sans date de retour.

Cas réels :
  Une agence (27/11) : « Florent est indisponible. Pour toute demande, merci de
    contacter Nicolas Martin : n.martin@… »
  Un théâtre municipal (29/11) : « Absente actuellement, je vous remercie
    d'adresser votre mail à accueil@… ». Rudy : « cet email n'aurait pas dû
    remonter dans le dashboard, par contre t'aurais dû récup le contact ».

Lead Finder inscrit l'adresse ; le dashboard ne doit rien montrer. Un relais daté
(« jusqu'au 4 décembre ») reste écarté : il ne vaut que quelques jours.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.recommandation import lire_recommandation  # noqa: E402

THEATRE = ("Bonjour,<br><br>Absente actuellement, je vous remercie d'adresser votre mail à "
        "accueil@theatre-exemple.fr.<br>Il sera traité dans les meilleurs délais."
        "<br><br>Je vous remercie pour votre compréhension.<br><br>Bien cordialement,<br><br>"
        "Anne Durand<br>Direction & programmation")
AGENCE = ("Bonjour, Florent est indisponible. Pour toute demande, merci de contacter "
               "Nicolas Martin : n.martin@agence-exemple.com. Cordialement")
DATEE = ("Bonjour, absente jusqu'au 4 décembre, je vous remercie d'adresser votre mail à "
         "accueil@exemple.fr. Cordialement")
POLIE = "Bonjour, je vous remercie de votre message, je suis absente. Contact : x@exemple.fr. Cordialement"


def test_absence_qui_passe_la_main_est_recuperee():
    assert lire_recommandation(THEATRE, "direction@theatre-exemple.fr") == ["accueil@theatre-exemple.fr"]
    assert lire_recommandation(AGENCE, "f.durand@agence-exemple.com") == ["n.martin@agence-exemple.com"]


def test_relais_date_ou_simple_merci_reste_ecarte():
    assert lire_recommandation(DATEE, "a@exemple.fr") == []
    assert lire_recommandation(POLIE, "a@exemple.fr") == []


if __name__ == "__main__":
    from tests._runner import run
    sys.exit(run(globals()))
