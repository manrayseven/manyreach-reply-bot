# -*- coding: utf-8 -*-
"""File des maquettes demandées depuis le tableau de bord (Rudy, 30/11).

    « Un bouton "Envoyer maquette" qui récupère les éléments des derniers
      messages et les réponses du contact, génère une maquette de home poussée
      pour un effet "wow", la dépose dans WordPress, récupère le lien et
      l'envoie en réponse SEULEMENT 36 h après la réponse de l'utilisateur. »

Trois acteurs se partagent une seule fiche par prospect (HASH `bot:maquettes`) :

  1. le tableau de bord, au clic : état « demandee » ;
  2. le PC (Outils refonte/maquettes-auto.mjs), seul à pouvoir fabriquer une
     maquette (agent Claude, captures, WordPress) : « en_cours » puis « prete »
     avec le lien. Il passe par /api/maquettes, signé avec la clé ManyReach
     que les deux côtés connaissent déjà ;
  3. le cron (/api/cron) : envoie le message quand la maquette est prête ET
     que 36 h se sont écoulées depuis la dernière réponse du prospect, en
     jours ouvrés, en journée.

Ce module ne contient que la logique ; il ne parle pas à ManyReach lui-même
sauf dans `envoyer_dues`, qui reçoit son client en paramètre (testable).
"""
from __future__ import annotations

import hashlib
import hmac
import html
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

try:
    from zoneinfo import ZoneInfo
    PARIS = ZoneInfo("Europe/Paris")
except Exception:  # noqa: BLE001
    PARIS = timezone(timedelta(hours=1))

CLE = "bot:maquettes"          # HASH email -> fiche JSON
CLE_PC = "bot:maquettes_pc"    # dernier passage du PC (battement)

DEMANDEE = "demandee"
EN_COURS = "en_cours"
PRETE = "prete"
ENVOI = "envoi"                # verrou pendant l'appel ManyReach
ENVOYEE = "envoyee"
ECHEC = "echec"
ANNULEE = "annulee"

DELAI = timedelta(hours=36)
HEURE_DEBUT, HEURE_FIN = 9, 19   # fenêtre d'envoi, heure de Paris
ESSAIS_MAX = 3
PAUSE_ECHEC = timedelta(minutes=30)
# Jamais recontactés, même pour une maquette demandée avant (désinscription).
STATUTS_STOP = ("Unsub", "Hostile", "Blacklisted")

# ── Le message (texte de Rudy, 30/11, mot pour mot) ─────────────────────────
MESSAGE = """Bonjour,

Voici la première version de votre nouveau site : {lien}

C’est une base de réflexion : je peux l'ajuster selon vos remarques (plus sobre, plus dynamique, ce qui manque), puis j’ajouterai les autres pages. Nous pouvons aussi repartir de zéro si le rendu est hors sujet. Dans tous les cas, l'idée est de vous proposer gratuitement une maquette qui vous convienne avant de contractualiser.
{prix}
La maquette restera visible 3 jours sur le serveur. J'aurais besoin de savoir si elle vous plaît (on peut la modifier encore une fois). Si c'est le cas, dans l'optique d'une refonte de votre site, auriez-vous 15 minutes au téléphone (sur quel numéro ?) pour la regarder ensemble ?

Bien à vous,
Rudy Viard"""

# Seulement si le prospect a demandé un prix avant tout le reste.
PRIX = """
Côté budget, deux formules :

Sans apport : 89 € HT par mois pendant 36 mois, puis 50 € HT par mois. Rien à payer au départ. Hébergement, nom de domaine, maintenance et modifications courantes compris (si besoin). Le site vous appartient au bout des 36 mois.

Création : 990 € HT, une fois. Le site vous appartient dès le paiement. En option, le suivi à 50 € HT par mois, sans engagement : hébergement et nom de domaine (si besoin), maintenance et modifications courantes jusqu'à 2 h par mois. Sans le suivi, vous repartez avec votre site et votre domaine, et les modifications se font sur devis.
"""


def texte(lien: str, prix: bool = False) -> str:
    return MESSAGE.format(lien=lien, prix=PRIX if prix else "")


def corps_html(lien: str, prix: bool = False) -> str:
    """Le même message en HTML : paragraphes, lien cliquable."""
    t = texte("\x00", prix)
    paras = [p.strip("\n") for p in re.split(r"\n\s*\n", t) if p.strip()]
    lien_html = f'<a href="{html.escape(lien, quote=True)}">{html.escape(lien)}</a>'
    out = []
    for p in paras:
        h = html.escape(p).replace("\n", "<br>").replace("\x00", lien_html)
        out.append(f"<p>{h}</p>")
    return "".join(out)


# ── Quand envoyer ───────────────────────────────────────────────────────────
def _aware(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def prochain_creneau(d: datetime) -> datetime:
    """Premier instant >= d tombant un jour ouvré entre 9 h et 19 h (Paris)."""
    p = _aware(d).astimezone(PARIS)
    for _ in range(10):
        if p.weekday() >= 5:
            p = (p + timedelta(days=7 - p.weekday())).replace(hour=HEURE_DEBUT, minute=0, second=0, microsecond=0)
            continue
        if p.hour < HEURE_DEBUT:
            p = p.replace(hour=HEURE_DEBUT, minute=0, second=0, microsecond=0)
        elif p.hour >= HEURE_FIN:
            p = (p + timedelta(days=1)).replace(hour=HEURE_DEBUT, minute=0, second=0, microsecond=0)
            continue
        break
    return p.astimezone(timezone.utc)


def echeance(derniere_reponse: datetime) -> datetime:
    """36 h après la dernière réponse du prospect, ramené en jour ouvré et en journée."""
    return prochain_creneau(_aware(derniere_reponse) + DELAI)


def depuis_iso(v: Any) -> datetime | None:
    try:
        return _aware(datetime.fromisoformat(str(v).replace("Z", "+00:00")))
    except (TypeError, ValueError):
        return None


# ── Signature des échanges avec le PC ───────────────────────────────────────
def signature(secret: str, horodatage: str, corps: str = "") -> str:
    msg = f"maquettes|{horodatage}|{corps}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def signature_valide(secret: str, horodatage: str, corps: str, sig: str,
                     maintenant: datetime | None = None, tolerance_s: int = 300) -> bool:
    if not secret or not horodatage or not sig:
        return False
    try:
        t = int(horodatage)
    except ValueError:
        return False
    now = int((maintenant or datetime.now(timezone.utc)).timestamp())
    if abs(now - t) > tolerance_s:
        return False
    return hmac.compare_digest(signature(secret, horodatage, corps), sig)


# ── Stockage (KV) ───────────────────────────────────────────────────────────
def _kv():
    from src import kvstore  # import tardif : testable sans KV
    return kvstore


def _maintenant() -> str:
    return datetime.now(timezone.utc).isoformat()


def fiche(email: str) -> dict | None:
    kv = _kv()
    if not kv.kv_available():
        return None
    brut = kv._cmd("HGET", CLE, (email or "").lower().strip())
    if not brut:
        return None
    try:
        return json.loads(brut)
    except (json.JSONDecodeError, TypeError):
        return None


def toutes() -> list[dict]:
    kv = _kv()
    if not kv.kv_available():
        return []
    res = kv._cmd("HGETALL", CLE)
    brut: list[str] = []
    if isinstance(res, dict):
        brut = [str(v) for v in res.values()]
    elif isinstance(res, list):
        brut = [str(res[i + 1]) for i in range(0, len(res) - 1, 2)]
    out = []
    for b in brut:
        try:
            out.append(json.loads(b))
        except (json.JSONDecodeError, TypeError):
            pass
    return sorted(out, key=lambda f: str(f.get("demandee_le", "")), reverse=True)


def _ecrire(f: dict) -> None:
    _kv()._cmd("HSET", CLE, f["email"], json.dumps(f, ensure_ascii=False))


def demander(email: str, info: dict) -> dict | None:
    """Clic sur « Envoyer maquette ». Une nouvelle demande remplace une fiche
    terminée (envoyée, annulée, échouée) ; elle ne touche pas une maquette en
    cours de fabrication ou déjà prête (double clic)."""
    kv = _kv()
    em = (email or "").lower().strip()
    if not em or not kv.kv_available():
        return None
    ancienne = fiche(em) or {}
    if ancienne.get("etat") in (DEMANDEE, EN_COURS, PRETE, ENVOI):
        return ancienne
    f = {k: v for k, v in (info or {}).items() if v not in (None, "")}
    f.update({"email": em, "etat": DEMANDEE, "demandee_le": _maintenant(), "essais": 0})
    if ancienne.get("slug"):
        f.setdefault("slug", ancienne["slug"])
    _ecrire(f)
    return f


# Champs que le PC a le droit d'écrire. L'état ne peut aller que vers ceux-là :
# jamais « envoyee » (seul le cron envoie) ni « demandee ».
CHAMPS_PC = {"etat", "lien", "slug", "prix", "modele", "erreur", "essais", "debut",
             "prete_le", "client", "journal", "correction"}
ETATS_PC = {EN_COURS, PRETE, ECHEC}


def maj(email: str, champs: dict, depuis_pc: bool = False) -> dict | None:
    f = fiche(email)
    if not f:
        return None
    ch = dict(champs or {})
    if depuis_pc:
        ch = {k: v for k, v in ch.items() if k in CHAMPS_PC}
        if "etat" in ch and ch["etat"] not in ETATS_PC:
            ch.pop("etat")
        # Une fiche annulée ou déjà envoyée ne se rouvre pas depuis le PC.
        if f.get("etat") in (ANNULEE, ENVOYEE, ENVOI):
            return f
        if ch.get("etat") == PRETE and not str(ch.get("lien") or f.get("lien") or "").startswith("https://"):
            ch["etat"] = ECHEC
            ch["erreur"] = "maquette prête sans lien https"
    f.update(ch)
    f["maj_le"] = _maintenant()
    _ecrire(f)
    return f


def annuler(email: str) -> dict | None:
    f = fiche(email)
    if not f or f.get("etat") in (ENVOYEE, ENVOI):
        return f
    return maj(email, {"etat": ANNULEE, "annulee_le": _maintenant()})


def a_fabriquer(fiches: list[dict], maintenant: datetime | None = None) -> list[dict]:
    """Ce que le PC doit prendre : les demandes neuves, les échecs à retenter
    (au plus ESSAIS_MAX, une heure d'écart) et les « en cours » abandonnés
    (PC éteint en pleine fabrication : plus de 3 h sans nouvelle)."""
    now = maintenant or datetime.now(timezone.utc)
    out = []
    for f in fiches:
        etat, essais = f.get("etat"), int(f.get("essais") or 0)
        vu = depuis_iso(f.get("maj_le") or f.get("demandee_le")) or now
        if etat == DEMANDEE:
            out.append(f)
        elif etat == ECHEC and essais < ESSAIS_MAX and now - vu >= timedelta(hours=1):
            out.append(f)
        elif etat == EN_COURS and essais < ESSAIS_MAX and now - vu >= timedelta(hours=3):
            out.append(f)
    return sorted(out, key=lambda f: str(f.get("demandee_le", "")))


def battement(info: dict) -> None:
    kv = _kv()
    if kv.kv_available():
        kv._cmd("SET", CLE_PC, json.dumps({**(info or {}), "at": _maintenant()}, ensure_ascii=False))


def dernier_battement() -> dict:
    kv = _kv()
    if not kv.kv_available():
        return {}
    try:
        return json.loads(kv._cmd("GET", CLE_PC) or "{}")
    except (json.JSONDecodeError, TypeError):
        return {}


# ── Envoi (appelé par le cron) ──────────────────────────────────────────────
def dues_possibles(fiches: list[dict], maintenant: datetime | None = None) -> list[dict]:
    """Fiches prêtes dont l'échéance connue est passée, ou pas encore calculée.
    Ne lit pas ManyReach : sert à décider si le cron doit y consacrer un tour."""
    now = maintenant or datetime.now(timezone.utc)
    out = []
    for f in fiches:
        if f.get("etat") == ENVOI:
            # Verrou resté posé (passage coupé pendant l'envoi) : on ne renvoie
            # JAMAIS à l'aveugle ; on revérifie le fil après 15 min.
            vu = depuis_iso(f.get("maj_le")) or now
            if now - vu >= timedelta(minutes=15):
                out.append(f)
            continue
        if f.get("etat") != PRETE:
            continue
        # Échec récent : on laisse passer PAUSE_ECHEC, sinon chaque passage du
        # cron (toutes les 5 min) lui serait consacré et plus aucune réponse de
        # prospect ne serait traitée.
        pause = depuis_iso(f.get("pause_jusqua"))
        if pause is not None and pause > now:
            continue
        e = depuis_iso(f.get("echeance"))
        verifie = depuis_iso(f.get("echeance_vue_le"))
        if e is None or e <= now or verifie is None or now - verifie >= timedelta(hours=2):
            out.append(f)
    return out


def _deja_envoyee(fil: list, lien: str, depuis: datetime | None) -> bool:
    if not lien:
        return False
    for m in fil:
        if m.type in ("Sent", "SentManual") and lien in (m.body or ""):
            if depuis is None or m.created_at >= depuis:
                return True
    return False


def traiter(f: dict, client: Any, maintenant: datetime | None = None,
            ecrire: Callable[[str, dict], Any] | None = None) -> str:
    """Décide et, si l'heure est venue, envoie. Rend un mot pour le journal."""
    now = maintenant or datetime.now(timezone.utc)
    ecrire = ecrire or (lambda em, ch: maj(em, ch))
    em = f["email"]
    pid = f.get("prospect_id")
    if not pid:
        p = client.find_prospect_by_email(em)
        if not p:
            ecrire(em, {"etat": ECHEC, "erreur": "prospect introuvable dans ManyReach"})
            return "introuvable"
        pid = p.prospect_id
    else:
        # L'état peut avoir changé depuis le clic : on relit la fiche.
        p = client.get_prospect(int(pid))
    if getattr(p, "sending_status", "") in STATUTS_STOP:
        ecrire(em, {"etat": ANNULEE, "annulee_le": now.isoformat(),
                    "erreur": "le prospect s'est désinscrit : rien n'est envoyé"})
        return "désinscrit"
    fil = sorted(client.get_prospect_thread(int(pid)), key=lambda m: m.created_at)
    reponses = [m for m in fil if m.type == "Reply"]
    if not reponses:
        ecrire(em, {"etat": ECHEC, "erreur": "aucune réponse du prospect dans le fil"})
        return "sans réponse"
    derniere = reponses[-1]
    demandee = depuis_iso(f.get("demandee_le"))

    # Déjà parti (à la main par Rudy, ou envoi coupé après l'appel) : on le note, on ne double pas.
    if _deja_envoyee(fil, f.get("lien", ""), demandee):
        ecrire(em, {"etat": ENVOYEE, "envoyee_le": now.isoformat(), "note": "lien déjà présent dans le fil"})
        return "déjà envoyée"
    if f.get("etat") == ENVOI:
        # Verrou ancien sans trace dans le fil : l'envoi n'a pas eu lieu.
        ecrire(em, {"etat": PRETE})

    e = echeance(derniere.created_at)
    if now < e:
        ecrire(em, {"echeance": e.isoformat(), "echeance_vue_le": now.isoformat(), "etat": PRETE})
        return "attend"
    if now != prochain_creneau(now):
        ecrire(em, {"echeance": prochain_creneau(now).isoformat(), "echeance_vue_le": now.isoformat(), "etat": PRETE})
        return "hors créneau"

    ecrire(em, {"etat": ENVOI, "echeance": e.isoformat()})
    try:
        client.send_reply(derniere.message_id, corps_html(f["lien"], bool(f.get("prix"))))
    except Exception as exc:  # noqa: BLE001
        ecrire(em, {"etat": PRETE, "erreur": f"envoi échoué : {str(exc)[:160]}",
                    "pause_jusqua": (now + PAUSE_ECHEC).isoformat()})
        return "échec envoi"
    ecrire(em, {"etat": ENVOYEE, "envoyee_le": now.isoformat(), "erreur": ""})
    return "envoyée"


def envoyer_dues(client: Any, budget_s: float = 20.0) -> dict:
    import time
    t0 = time.monotonic()
    bilan: dict[str, Any] = {}
    for f in dues_possibles(toutes()):
        if time.monotonic() - t0 > budget_s:
            bilan["reporte"] = "budget temps"
            break
        # VERROU ATOMIQUE (revue du 02/12, colmaté le 22/12) : l'état « envoi »
        # est écrit après une lecture, donc deux passages qui se chevauchent
        # pouvaient lire « prête » tous les deux et envoyer deux fois. Un SET NX
        # de deux minutes couvre la durée maximale d'un passage (60 s).
        if not _kv().acquire_send_lock(f"maquette:{f['email']}", ttl_seconds=120):
            bilan[f["email"]] = "déjà en cours dans un autre passage"
            continue
        try:
            bilan[f["email"]] = traiter(f, client)
        except Exception as exc:  # noqa: BLE001
            bilan[f["email"]] = f"erreur: {str(exc)[:120]}"
            maj(f["email"], {"erreur": str(exc)[:160], "pause_jusqua":
                             (datetime.now(timezone.utc) + PAUSE_ECHEC).isoformat()})
    return bilan
