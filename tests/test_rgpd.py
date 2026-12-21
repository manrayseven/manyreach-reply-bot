"""Demandes RGPD / juridiques (Rudy 15/12/2026).

Cas réel : une demande d'accès (art. 15 RGPD) du 06/11 a été classée
« désinscription » en silence ; personne n'a répondu, mise en demeure le 12/12.
Une demande RGPD doit TOUJOURS : stopper la prospection (blacklist + Unsub) ET
remonter en alerte, jamais recevoir de réponse automatique.

Lance sans pytest :  python tests/test_rgpd.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.actions import (  # noqa: E402
    ALERT_ONLY,
    ALWAYS_SILENT,
    AUTOSEND_ELIGIBLE,
    INTENT_PROSPECT_UPDATE,
)
from src.classifier import VALID_INTENTS, is_legal_request  # noqa: E402

DEMANDE_06_11 = (
    "Bonjour, J'ai reçu le 6 novembre votre email de prospection intitulé « Une maquette "
    "pour votre page d'accueil ». Je souhaite savoir comment vous avez obtenu l'adresse "
    "email. Au titre des articles 14 et 15 du RGPD, je vous demande de bien vouloir me "
    "communiquer la source précise de cette adresse email."
)
MISE_EN_DEMEURE = (
    "Le délai légal d'un mois étant désormais dépassé, je vous mets en demeure de répondre "
    "à ma demande initiale sous huit jours. À défaut, je saisirai la CNIL."
)


def test_detecte_les_vraies_demandes():
    assert is_legal_request(DEMANDE_06_11)
    assert is_legal_request(MISE_EN_DEMEURE)
    assert is_legal_request("Je souhaite exercer mon droit d'accès à mes données.")
    assert is_legal_request("Merci d'appliquer mon droit à l'effacement.")
    assert is_legal_request("Où avez-vous trouvé mes données personnelles ?")
    assert is_legal_request("", subject="Demande RGPD")
    assert is_legal_request("Je transmets à mon avocat.")
    assert is_legal_request("Prospection sans consentement, article L.34-5 du code des postes.")
    # Cas réel du 26/10 : opposition sans le mot « RGPD » dans l'objet.
    assert is_legal_request("", subject="Opposition à la prospection – x@gmail.com")
    assert is_legal_request("Je m'oppose : article 21.2 du RGPD et CPCE.")


def test_ignore_les_reponses_ordinaires():
    assert not is_legal_request("Bonjour, pas intéressé merci.")
    assert not is_legal_request("Stop")
    assert not is_legal_request("Oui je veux bien voir la maquette, appelez-moi au 06 12 34 56 78.")
    assert not is_legal_request("Je suis avocat, et mon site a 10 ans, combien ça coûte ?")
    assert not is_legal_request("")


def test_intent_alerte_et_arret():
    assert "legal_request" in VALID_INTENTS
    assert "legal_request" in ALERT_ONLY
    assert "legal_request" not in ALWAYS_SILENT
    assert "legal_request" not in AUTOSEND_ELIGIBLE
    statut, actif, tags = INTENT_PROSPECT_UPDATE["legal_request"]
    assert statut == "Unsub" and actif is False and "bot:rgpd" in tags


def test_plan_blackliste_sans_repondre():
    from types import SimpleNamespace
    from src.actions import plan_actions
    from src.manyreach import Prospect

    reply = SimpleNamespace(from_email="x@gmail.com", message_id="m1", campaign_id=1,
                            subject="Re: maquette", body=DEMANDE_06_11, created_at=None)
    cls = SimpleNamespace(intent="legal_request", confidence=0.99, key_phrase="",
                          redirected_email=None, redirected_to=None, language="fr")
    prospect = Prospect.from_api({"prospectId": 7, "email": "x@gmail.com",
                                  "sendingStatus": "Won", "tags": []})
    plan = plan_actions(reply=reply, prospect=prospect, classification=cls, draft=None,
                        min_autosend_confidence=0.8, has_calendar_slots=False)
    kinds = [a.kind for a in plan.actions]
    assert "blacklist_email" in kinds
    # Même un client « Won » passe en Unsub : l'opposition prime.
    assert any(a.kind == "update_prospect" and a.payload["sending_status"] == "Unsub"
               for a in plan.actions)
    assert "send_reply" not in kinds and "send" not in kinds


def test_le_bot_ne_saute_plus_une_demande_rgpd():
    """Garde-fous du code du bot : prospect désinscrit, expéditeur inconnu et fil
    clôturé ne doivent plus rendre une demande RGPD silencieuse."""
    src = (Path(__file__).resolve().parents[1] / "scripts" / "run_bot.py").read_text(encoding="utf-8")
    assert "and not _legal\n                    and prospect.sending_status in (\"Unsub\", \"Hostile\")" in src
    assert "and not args.reprocess\n                    and not _legal\n                ):" in src
    assert 'if _closed and not _reopen and classification.intent != "legal_request":' in src
    assert '"blacklist_email")]' in src


if __name__ == "__main__":
    from tests._runner import run
    sys.exit(1 if run(globals()) else 0)
