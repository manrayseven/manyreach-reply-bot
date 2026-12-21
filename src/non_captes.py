# -*- coding: utf-8 -*-
"""E-mails de prospects arrivés HORS ManyReach (Rudy, 18/12/2026).

Un prospect qui écrit un nouvel e-mail au lieu de répondre, change l'objet ou
fait écrire un collègue arrive dans la boîte d'envoi, mais ManyReach ne
l'enregistre pas : il n'apparaît ni dans son inbox ni dans ce tableau de bord,
et le prospect continue de recevoir les relances.

Le PC (scripts/emails_non_captes.mjs) lit les boîtes et dépose ces e-mails ici
par /api/non_captes, signé avec la clé ManyReach que les deux côtés
connaissent déjà (comme /api/validations). Chacun devient une ALERTE du
tableau de bord, une seule fois. Rien n'est envoyé ni classé par ici : Rudy
répond depuis l'alerte.

Rudy : « je voudrais que ça les mette dans le dashboard pour que j'y réponde
de là (je m'en fous d'avoir une page ouverte sur laquelle je ne peux rien
faire) ».
"""
from __future__ import annotations

import hashlib
import hmac
from datetime import datetime, timedelta, timezone

CLE_FAITS = "bot:non_captes:faits"   # SET des e-mails déjà déposés
GARDER = timedelta(days=14)
MAX_FICHES = 100
TAILLES = {"id": 200, "de": 200, "boite": 200, "sujet": 300, "texte": 4000,
           "recu_le": 40, "client_id": 40, "client_name": 80}


def signature(secret: str, horodatage: str, corps: str = "") -> str:
    return hmac.new(secret.encode("utf-8"),
                    f"non_captes|{horodatage}|{corps}".encode("utf-8"),
                    hashlib.sha256).hexdigest()


def signature_valide(secret: str, horodatage: str, corps: str, sig: str,
                     maintenant: datetime | None = None, tolerance_s: int = 300) -> bool:
    if not secret or not horodatage or not sig:
        return False
    try:
        t = int(horodatage)
    except ValueError:
        return False
    now = int((maintenant or datetime.now(timezone.utc)).timestamp())
    return abs(now - t) <= tolerance_s and hmac.compare_digest(
        signature(secret, horodatage, corps), sig)


def _date(v) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(v or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def nettoyer(brut: dict, maintenant: datetime | None = None) -> dict | None:
    """Une fiche venue du PC, réduite aux champs connus. None si inutilisable."""
    if not isinstance(brut, dict):
        return None
    f = {k: str(brut.get(k) or "").strip()[:n] for k, n in TAILLES.items()}
    f["de"] = f["de"].lower()
    recu = _date(f["recu_le"])
    if not f["id"] or "@" not in f["de"] or not recu:
        return None
    if (maintenant or datetime.now(timezone.utc)) - recu > GARDER:
        return None
    f["recu_le"] = recu.isoformat()
    f["legal"] = bool(brut.get("legal"))
    return f


def entree(f: dict, maintenant: datetime | None = None) -> dict:
    """L'alerte du tableau de bord pour un e-mail non capté."""
    recu = _date(f["recu_le"])
    jour = recu.strftime("%d/%m") if recu else ""
    vers = f" dans la boîte {f['boite']}" if f.get("boite") else ""
    return {
        "at": (maintenant or datetime.now(timezone.utc)).isoformat(),
        "reply_at": f["recu_le"],
        "from": f["de"],
        "subject": f.get("sujet") or "(sans objet)",
        # Une demande RGPD garde son étiquette : délai légal d'un mois.
        "intent": "legal_request" if f.get("legal") else "ask_more_info",
        "status": f"🔔 ALERTE — e-mail reçu hors ManyReach le {jour}{vers}",
        "reply": f.get("texte") or "(texte illisible : ouvre la boîte d'envoi)",
        "response": "(rien d'envoyé — à traiter par Rudy)",
        "replied": False,
        "prospect_email": f["de"],
        # Pas de message ManyReach : l'envoi retrouve le fil à partir de l'adresse.
        "message_id": "",
        "hors_manyreach": True,
        "client_id": f.get("client_id") or None,
        "client_name": f.get("client_name") or None,
    }


def _kv():
    from src import kvstore
    return kvstore


def deposer(fiches: list, maintenant: datetime | None = None) -> int:
    """Crée une alerte par e-mail jamais déposé. Renvoie le nombre d'alertes créées."""
    kv = _kv()
    n = 0
    for brut in (fiches or [])[:MAX_FICHES]:
        f = nettoyer(brut, maintenant)
        if not f:
            continue
        # SADD rend 1 seulement la première fois : jamais deux alertes pour un e-mail.
        if str(kv._cmd("SADD", CLE_FAITS, f["id"])) != "1":
            continue
        kv.log_action(entree(f, maintenant))
        n += 1
    return n


def retirer(adresses: list) -> int:
    """Ferme les alertes « hors ManyReach » de ces adresses, comme la croix.

    Le PC s'en sert quand un e-mail qu'il a déposé se révèle déjà traité (un
    rattrapage a fait remonter des demandes closes le 21/12/2026). Il ne peut
    fermer que ses propres dépôts, jamais une alerte du robot.
    """
    kv = _kv()
    voulues = {str(a or "").strip().lower() for a in (adresses or [])[:MAX_FICHES]} - {""}
    if not voulues:
        return 0
    n = 0
    for a in kv.recent_alerts():
        de = str(a.get("from") or "").lower()
        if a.get("hors_manyreach") and de in voulues and a.get("at"):
            kv.dismiss_alert(f"{a['at']}|{de}")
            n += 1
    return n
