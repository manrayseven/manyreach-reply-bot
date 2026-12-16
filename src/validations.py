# -*- coding: utf-8 -*-
"""Validations antispam relevées dans les boîtes d'envoi (Rudy, 16/12/2026).

MailInBlack, Buzzee, HUMail, SpamRock, SpamNo… bloquent notre email tant qu'un
humain n'a pas cliqué leur lien. ManyReach ne nous transmet PAS ces messages :
0 sur 9 404 réponses lues le 16/12, alors que les boîtes d'envoi en avaient
reçu plus de 80 en quatorze jours. Le tableau de bord ne pouvait donc rien
montrer, et un bouton vers ManyReach aurait mené à une page vide.

Le PC (scripts/validations_boites.mjs) lit les boîtes, prend le lien dans
l'email d'origine et le dépose ici par /api/validations, signé avec la clé
ManyReach que les deux côtés connaissent déjà (comme /api/maquettes).
Rudy clique lui-même : rien n'est jamais validé automatiquement.
"""
from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

CLE = "bot:validations"            # HASH id -> fiche JSON
CLE_RELEVE = "bot:validations_releve"
GARDER = timedelta(days=14)
MAX_FICHES = 300
CHAMPS = ("id", "filtre", "contact", "sujet", "boite", "lien", "recu_le", "expire_le", "client_id")

# Ces liens viennent d'emails reçus : on ne rend cliquables QUE les services de
# validation connus, jamais une adresse quelconque (hameçonnage).
DOMAINES = ("mail-buzzee.fr", "mailinblack.com", "humail.link", "security-mail.net",
            "spamrock.com", "spamno.net", "oryanoo.com", "spamenmoins.com",
            "boxbe.com", "altospam.com")


def lien_sur(url: str) -> bool:
    try:
        u = urlparse(str(url or "").strip())
        hote = (u.hostname or "").lower()
    except ValueError:
        return False
    return u.scheme in ("http", "https") and any(
        hote == d or hote.endswith("." + d) for d in DOMAINES)


def signature(secret: str, horodatage: str, corps: str = "") -> str:
    return hmac.new(secret.encode("utf-8"),
                    f"validations|{horodatage}|{corps}".encode("utf-8"),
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


def nettoyer(brut: dict) -> dict | None:
    """Une fiche venue du PC, réduite aux champs connus. None si inutilisable."""
    if not isinstance(brut, dict):
        return None
    f = {k: str(brut.get(k) or "").strip()[:2000 if k == "lien" else 300] for k in CHAMPS}
    if not f["id"] or not _date(f["recu_le"]):
        return None
    if not lien_sur(f["lien"]):
        f["lien"] = ""
    return f


def encore_utile(f: dict, maintenant: datetime | None = None) -> bool:
    now = maintenant or datetime.now(timezone.utc)
    recu, fin = _date(f.get("recu_le")), _date(f.get("expire_le"))
    return bool(recu) and now - recu <= GARDER and not (fin and fin <= now)


def _kv():
    from src import kvstore
    return kvstore


def deposer(fiches: list, maintenant: datetime | None = None) -> int:
    kv = _kv()
    n = 0
    for brut in (fiches or [])[:MAX_FICHES]:
        f = nettoyer(brut)
        if f and encore_utile(f, maintenant):
            kv._cmd("HSET", CLE, f["id"], json.dumps(f, ensure_ascii=False))
            n += 1
    # Ménage : les liens morts ne doivent pas s'accumuler.
    for f in _lire():
        if not encore_utile(f, maintenant):
            kv._cmd("HDEL", CLE, f["id"])
    kv._cmd("SET", CLE_RELEVE, (maintenant or datetime.now(timezone.utc)).isoformat())
    return n


def _lire() -> list[dict]:
    raw = _kv()._cmd("HVALS", CLE)
    out = []
    for v in raw if isinstance(raw, list) else []:
        try:
            d = json.loads(v)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(d, dict) and d.get("id"):
            out.append(d)
    return out


def a_valider(maintenant: datetime | None = None) -> list[dict]:
    """Liens encore valables, les plus récents d'abord."""
    return sorted((f for f in _lire() if encore_utile(f, maintenant)),
                  key=lambda f: f.get("recu_le") or "", reverse=True)


def dernier_releve() -> str:
    v = _kv()._cmd("GET", CLE_RELEVE)
    return v if isinstance(v, str) else ""
