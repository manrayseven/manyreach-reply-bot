"""Statut posé par Rudy d'un clic dans le tableau de bord (21/12/2026).

Deux boutons sur chaque fiche : « Not interested » et « Unsubscribe ». Le clic
pose le statut dans ManyReach, coupe la séquence, puis la fiche se ferme comme
avec la croix. Même effet que le robot quand il classe lui-même un refus ou une
désinscription (src/actions.py), sans réponse envoyée.
"""
from __future__ import annotations

import time

from .actions import suivi_par_rudy

# QUOTA PARTAGÉ (Rudy 22/12, une désinscription refusée en plein passage du robot) :
# ManyReach accepte 60 appels par minute et par compte, et le robot, les
# relances et Lead Finder puisent dans le même quota. Le client ne réessaie
# qu'une fois, deux secondes plus tard : un clic tombé pendant un passage du
# robot échouait. Le clic attend donc que la minute se libère (la fonction
# Vercel dispose de 60 s ; la ligne a déjà disparu de l'écran).
PATIENCE_S = 40.0
PAUSE_S = 5.0


def _quota(exc: Exception) -> bool:
    return getattr(exc, "status", None) == 429


def _patienter(appel, *args, fin=None, dormir=time.sleep, horloge=time.monotonic, **kwargs):
    """Appelle ManyReach ; sur « quota dépassé », attend et recommence.
    `fin` : échéance commune à tous les appels d'un même clic."""
    fin = horloge() + PATIENCE_S if fin is None else fin
    while True:
        try:
            return appel(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001
            if not _quota(exc) or horloge() + PAUSE_S > fin:
                raise
            dormir(PAUSE_S)

# bouton -> (statut ManyReach, étiquette posée sur le prospect, libellé du journal)
STATUTS = {
    "NotInterested": ("NotInterested", "rudy:not-interested", "👎 Not interested"),
    "Unsub": ("Unsub", "rudy:unsub", "🚫 Unsubscribe"),
}


def poser(client, statut: str, email: str = "", prospect_id: str = "") -> str:
    """Pose le statut sur le prospect. Renvoie la ligne du journal.

    Lève ValueError si le bouton est inconnu ou le prospect introuvable : la
    fiche reste alors ouverte, rien n'est caché à Rudy.
    """
    if statut not in STATUTS:
        raise ValueError(f"statut inconnu : {statut!r}")
    cible, etiquette, libelle = STATUTS[statut]
    fin = time.monotonic() + PATIENCE_S   # une seule patience pour tout le clic
    prospect = None
    if str(prospect_id).strip().isdigit():
        try:
            prospect = _patienter(client.get_prospect, int(prospect_id), fin=fin)
        except Exception as exc:  # noqa: BLE001 — fiche d'un autre compte : on cherche par adresse
            if _quota(exc):
                raise
            prospect = None
    if prospect is None and email:
        prospect = _patienter(client.find_prospect_by_email, email.strip().lower(), fin=fin)
    if prospect is None:
        raise ValueError("prospect introuvable dans ManyReach")
    # Un client gagné ou un rendez-vous pris ne redevient pas « pas intéressé »
    # sur un clic : ces statuts-là, Rudy les change dans ManyReach. Une
    # désinscription, elle, passe toujours.
    if statut == "NotInterested" and suivi_par_rudy(prospect):
        return f"{libelle} : statut « {prospect.sending_status} » gardé, fiche fermée"
    _patienter(client.update_prospect, prospect.prospect_id, sending_status=cible,
               sending_active=False, fin=fin)
    try:
        client.add_prospect_tag(prospect.prospect_id, client.ensure_tag(etiquette))
    except Exception:  # noqa: BLE001 — l'étiquette est un repère, le statut est posé
        pass
    return f"{libelle} posé dans ManyReach, séquence arrêtée"
