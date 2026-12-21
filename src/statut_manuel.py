"""Statut posé par Rudy d'un clic dans le tableau de bord (21/12/2026).

Deux boutons sur chaque fiche : « Not interested » et « Unsubscribe ». Le clic
pose le statut dans ManyReach, coupe la séquence, puis la fiche se ferme comme
avec la croix. Même effet que le robot quand il classe lui-même un refus ou une
désinscription (src/actions.py), sans réponse envoyée.
"""
from __future__ import annotations

from .actions import suivi_par_rudy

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
    prospect = None
    if str(prospect_id).strip().isdigit():
        try:
            prospect = client.get_prospect(int(prospect_id))
        except Exception:  # noqa: BLE001 — fiche d'un autre compte : on cherche par adresse
            prospect = None
    if prospect is None and email:
        prospect = client.find_prospect_by_email(email.strip().lower())
    if prospect is None:
        raise ValueError("prospect introuvable dans ManyReach")
    # Un client gagné ou un rendez-vous pris ne redevient pas « pas intéressé »
    # sur un clic : ces statuts-là, Rudy les change dans ManyReach. Une
    # désinscription, elle, passe toujours.
    if statut == "NotInterested" and suivi_par_rudy(prospect):
        return f"{libelle} : statut « {prospect.sending_status} » gardé, fiche fermée"
    client.update_prospect(prospect.prospect_id, sending_status=cible, sending_active=False)
    try:
        client.add_prospect_tag(prospect.prospect_id, client.ensure_tag(etiquette))
    except Exception:  # noqa: BLE001 — l'étiquette est un repère, le statut est posé
        pass
    return f"{libelle} posé dans ManyReach, séquence arrêtée"
