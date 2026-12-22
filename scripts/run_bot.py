"""CLI runner for the ManyReach reply bot.

Usage examples (PowerShell, from project root):

    # Dry-run on the 5 most recent replies — no writes to ManyReach
    python scripts/run_bot.py --limit 5

    # Live run with auto-send for safe intents (after dry-run validation)
    python scripts/run_bot.py --no-dry-run --limit 20

    # Process only one specific campaign
    python scripts/run_bot.py --campaign 11572 --limit 10

Outputs:
- Console: human-readable summary of each reply, classification, draft, planned actions.
- logs/run_<timestamp>.jsonl: one JSON line per reply for audit + idempotence.

Idempotence: a reply already processed (its messageId appears in logs/processed_messages.txt)
is skipped on subsequent runs.
"""
from __future__ import annotations

import argparse
import json
import os
import zlib
import random
import re
import sys
import textwrap
import time
import traceback
from dataclasses import replace as _dc_replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Make `src.*` importable when running this script directly.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

import yaml  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

from src.actions import (  # noqa: E402
    ALERT_ONLY,
    ALWAYS_SILENT,
    AUTOSEND_ELIGIBLE,
    is_lead_in_progress,
    execute_plan,
    plan_actions,
    plan_mailinblack_actions,
    suivi_par_rudy,
)
from src.classifier import Classifier, _strip_html, _trim_quoted_history, is_legal_request, is_stop_signal  # noqa: E402
from src.conversation import build_history  # noqa: E402
from src import clients as _clients  # noqa: E402
from src.drafter import Drafter  # noqa: E402
from src.fixed_replies import (  # noqa: E402
    _is_bare_no,
    fixed_draft,
    quick_classification,
    quick_intent,
)
from src.manyreach import (  # noqa: E402
    ManyReachClient,
    detect_antispam_challenge,
    extract_challenge_url,
    is_bounce_or_auto,
)

# Marqueurs de REFUS CLAIR : on n'auto-répond (not_interested_polite) QUE si l'un
# d'eux est présent. Sinon = message ambigu/vide/pas compris → ALERTE (Rudy
# tranche), jamais une réponse auto au pif (feedback Rudy 10/08).
_CLEAR_NO_MARKERS = (
    "non merci", "non,", "non.", "pas intéress", "pas interess",
    "ne suis pas intéress", "ne sommes pas intéress", "ça ne m'intéresse pas",
    "ne m'intéresse pas", "intéresse pas", "interesse pas", "intéresse plus",
    "pas besoin", "pas de besoin", "aucun besoin",
    "rien besoin", "n'ai pas besoin", "n'avons pas besoin",
    "pas concerné", "pas concerne", "pas pour nous", "pas un sujet",
    "ne souhaite pas", "ne souhaitons pas", "sans suite", "ne donnerai pas suite",
    "ne donnerons pas suite", "bonne continuation", "merci mais non",
    "not interested", "no thanks", "no thank", "pas d'intérêt", "pas d'interet",
    "stop", "désabonn", "desabonn", "désinscri", "desinscri",
    # Rudy 13/11 (mêmes ajouts que _CLEAR_NO de src/fixed_replies.py).
    "non je vous remercie", "pas nécessaire", "pas necessaire", "décliner",
    "decliner", "pas d'actualité", "pas d'actualite", "on oublie",
)

# DÉJÀ ÉQUIPÉ, dit PLATEMENT : c'est un refus net, même sans négation. Rudy veut
# ces cas auto-gérés depuis le 11/08 (seules les objections ARGUMENTÉES doivent
# remonter) — sans cette liste, l'inversion du 06/11 les enverrait tous en
# alerte et noierait le dashboard.
_FLAT_REFUSAL_MARKERS = (
    "déjà équipé", "deja equipe", "déjà un prestataire", "deja un prestataire",
    "déjà une agence", "deja une agence", "déjà quelqu'un", "deja quelqu'un",
    "avons déjà", "avons deja", "j'ai déjà", "j'ai deja", "on a déjà", "on a deja",
    "en interne", "notre service communication", "service communication",
    "notre agence", "mon agence", "notre prestataire", "mon prestataire",
    "on s'en occupe", "je m'en occupe", "nous nous en occupons",
    "déjà fait", "deja fait", "déjà géré", "deja gere",
    # Refus de prix PLAT : objection sèche, sans besoin exprimé à côté. Un
    # prospect ENGAGÉ qui parle d'argent est capté bien avant, par les signaux
    # d'opportunité (cas dita.madrid) — ici il ne reste que le refus sec.
    "trop cher", "trop onéreux", "trop onereux", "hors budget",
    "pas les moyens", "pas le budget", "budget serré", "budget serre",
    # Les quatre faux positifs du 12/11, mot pour mot. Filet de sécurité : le
    # fond du correctif est la confiance graduée au classifieur ci-dessous, plus
    # les cas tranchés dans src/prompts/lecons.md.
    "déjà accompagné", "deja accompagne", "pas le besoin", "pas d'actualité",
    "pas d'actualite", "gère mes", "gere mes", "gère déjà", "gere deja",
    "s'occupe de mes", "s'en occupe déjà", "s'en occupe deja",
)

# LE REFUS N'EST PAS UNE SUITE DE MOTS COLLÉS (Rudy 16/11). Les deux listes
# ci-dessus sont des morceaux de phrase : « pas le besoin » ne voit pas
# « nous ne ressentons pas POUR L'INSTANT LE besoin » (Éliane Zimmer, 12/11,
# partie en alerte pour trois mots intercalés). On garde les listes comme
# filet, et on y ajoute la FORME : une négation, puis ce qui est nié, même
# séparés. C'est la même famille de correctif que `_nouvelle_adresse_annoncee`
# — décrire la structure plutôt que collectionner les formulations.
_REFUS_FORME_RE = re.compile(
    r"\b(pas|plus|aucun|aucune|nullement)\b[^.!?]{0,30}"
    r"\b(besoin|intéress|interess|intérêt|interet|utilité|utilite"
    r"|concerné|concerne|demandeur|preneur|d['’]actualité|d['’]actualite)",
    re.IGNORECASE)

# INVERSION (Rudy 06/11) : « auto-réponds sur les refus SANS AMBIGUÏTÉ ».
# Le garde-fou anti-devinette ne protégeait que not_interested_polite ; les deux
# objections "plates" partaient en réponse auto sur la seule foi du classifieur.
# C'est ce qui a clôturé dita.madrid, qui disait chercher quelqu'un comme Rudy.
# Désormais ces trois intents doivent TOUS montrer un refus explicite, sinon
# alerte. Le coût d'une alerte de trop est faible ; celui d'un lead clôturé non.
_AUTOSEND_NEEDS_CLEAR_NO = frozenset({
    "not_interested_polite",
    "objection_price",
    "objection_already_have_solution",
})

# HEURE / DATE dans la réponse du prospect → signal RDV FORT (feedback Rudy 18/08 :
# "si le prospect répond par une heure et/ou une date, il passe en ALERTE, je traite
# à la main, pour ne pas manquer une piste"). On matche :
#   - une heure : 14h, 14h30, 14 h, 14:30, 9 heures
#   - un jour de semaine : lundi…dimanche
#   - une date chiffrée : 15/03, 15-03, 15 mars / 3 septembre…
# ⚠️ À évaluer UNIQUEMENT sur le corps NETTOYÉ (réponse du prospect, sans la
# citation) — sinon les créneaux que RUDY a proposés dans le mail cité matcheraient
# toujours. Le garde-fou _has_refusal empêche de forcer sur un refus daté
# ("non merci, je suis pris en mars").
_DATETIME_RE = re.compile(
    r"\b\d{1,2}\s?h(?:\s?\d{2})?\b"                     # 14h / 14h30 / 14 h
    r"|\b\d{1,2}[:h]\d{2}\b"                            # 14:30
    r"|\b\d{1,2}\s?heures?\b"                           # 9 heures
    r"|\b(?:lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\b"
    r"|\b\d{1,2}[/-]\d{1,2}\b"                          # 15/03
    r"|\b\d{1,2}\s+(?:janvier|f[ée]vrier|mars|avril|mai|juin|juillet|"
    r"ao[uû]t|septembre|octobre|novembre|d[ée]cembre)\b",
    re.IGNORECASE,
)

# LE PROSPECT DÉCRIT SES LOCAUX = il répond aux questions de qualification →
# prospect ENGAGÉ, jamais un refus (Rudy 24/09 : une école qui répond « 13
# classes et l'espace administratif » recevait la clôture polie « déjà équipé »).
_DETAILS_RE = re.compile(
    r"\b\d{1,3}\s*(?:classes?|salles?|sections?|structures?|"
    r"[ée]tablissements?|cr[èe]ches?|b[âa]timents?|sites?|bureaux)\b"
    r"|\bsiret\b|\bétage unique\b|\betage unique\b|\bniveau unique\b"
    r"|\b\d{14}\b",  # numéro SIRET
    re.IGNORECASE,
)

# Adresse email citée DANS le corps : le prospect transmet un contact (service,
# collègue, mairie…) → piste exploitable, doit remonter en alerte.
_OTHER_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]{2,}")

# « Je transmets au bon interlocuteur » : le message part au décideur → piste en
# attente, pas un refus. ALERTE seule (Rudy 01/10) : répondre « auriez-vous des
# contacts en tête ? » à quelqu'un qui vient de dire qu'il fait suivre est absurde.
_FORWARDING_RE = re.compile(
    r"\bje\s+(?:lui\s+|vous\s+)?(?:le\s+|la\s+|les\s+)?transmet"
    r"|\bje\s+(?:lui\s+)?transf[èe]re"
    r"|\b(?:je\s+)?(?:lui\s+)?(?:le\s+|la\s+)?fais?\s+suivre"
    r"|\bje\s+ferai\s+suivre"
    r"|\bje\s+(?:lui\s+)?passe\s+(?:le\s+)?message"
    r"|\bje\s+(?:lui\s+)?en\s+parle"
    r"|\b(?:votre|le)\s+(?:message|mail|email|demande)\s+(?:lui\s+)?sera\s+transmis"
    r"|\bsera\s+transmis(?:e)?\s+(?:à|au|a\s+l)"
    r"|\btransmettre\s+(?:votre|ce)\s+(?:message|mail|email|demande)",
    re.IGNORECASE,
)

# RÉPONSE PAR CHIFFRE aux cold mails « Répondez 1, 2 ou 3 » : le corps se réduit
# au chiffre (« 1 », « 1. », « réponse 2 », « 3 ! »).
_DIGIT_CHOICE_RE = re.compile(r"^(?:r[ée]ponse\s*[:°]?\s*)?([123])\s*[.)!,-]?$", re.IGNORECASE)

# CHANGEMENT D'ADRESSE / DÉPART (Rudy 11/11) : ces réponses ne valent ni alerte
# ni réponse auto. Volontairement ÉTROIT — il faut que ce soit évident. Les
# mêmes familles que Lead Finder, qui exploite la nouvelle adresse de son côté
# (Lead Finder AI/src/pipeline/nouvelle-adresse.ts).
_ADDRESS_CHANGE_RE = re.compile(
    r"(changement d['’]adresse"
    r"|nouvelle adresse (mail|e-?mail|de contact|électronique|electronique)"
    # « n'est plus … » : la liste des participes était trop courte (Rudy 12/11,
    # cas arbolibre69 — « cette adresse e-mail n'est plus CONSULTÉE depuis un
    # certain temps »). On couvre les façons de dire qu'une boîte est morte.
    r"|(adresse|boite|boîte) (e-?mail |mail )?(a chang|ne sera plus|n['’]est plus "
    r"(valable|active|utilisée|utilisee|consultée|consultee|relevée|relevee"
    r"|surveillée|surveillee|suivie|lue|en service|d['’]actualité|d['’]actualite))"
    # « Merci de nous adresser votre demande à : … » — redirection explicite,
    # sans le mot « désormais » que la règle exigeait jusqu'ici.
    r"|(adresser|envoyer|transmettre|faire parvenir)[^.!?]{0,20}"
    r"(votre|vos|toute) (demande|demandes|message|messages|courrier|requête)"
    r"|(écrire|ecrire|écrivez|ecrivez|contactez|joindre)[^.!?]{0,30}"
    r"(désormais|desormais|dorénavant|dorenavant)"
    r"|(désormais|desormais|dorénavant|dorenavant)[^.!?]{0,30}"
    r"(à l['’]adresse|a l['’]adresse|sur l['’]adresse)"
    r"|a changé de propriétaire|a change de proprietaire"
    r"|ne (fais|fait|travaille) plus (partie|chez|pour|au sein)"
    # Le verbe seul, sans son auxiliaire (Rudy 11/11, cas bp2mmerel) : la règle
    # attendait « A quitté la société », il écrivait « J'AI quitté la société ».
    # `quitt[ée]` couvre « quitté » comme « quitte ».
    r"|quitt[ée] (la société|la societe|l['’]entreprise|l['’]effectif"
    r"|mes fonctions|ses fonctions|la structure|le cabinet|mon poste|son poste)"
    r"|n['’]est plus (en poste|dans l['’]entreprise|dans la société|parmi nous)"
    r"|nouvel interlocuteur"
    r"|no longer (with|works? (at|for)|employed)|left the company"
    r")", re.IGNORECASE)

# NOUVELLE ADRESSE ANNONCÉE, REPÉRÉE PAR LA FORME (Rudy 16/11, cas crearenov).
# « Notre adresse email (CONTACT) a changée ! Merci d'envoyer vos mails à :
# contact@<nouveau-domaine>.fr / et de supprimer : contact.<ancien>@gmail.com »
# Aucune des tournures ci-dessus n'y figure : la règle attendait « envoyer vos
# DEMANDES / MESSAGES / COURRIER », il a écrit « vos MAILS ». Ajouter « mails »
# à la liste ne ferait que repousser le prochain mot d'un cran — c'est le
# cinquième rattrapage de vocabulaire en une semaine.
#
# Le SIGNE ne dépend d'aucun mot : le message cite SA PROPRE adresse (celle à
# laquelle nous venons d'écrire) À CÔTÉ d'au moins une autre. Personne qui
# s'intéresse à l'offre ne vous réécrit l'adresse d'où il vous parle ; on ne la
# rappelle que pour dire de ne plus s'en servir. On exige en plus un message
# COURT : si la citation de l'échange n'a pas été coupée, notre propre adresse
# traîne encore dans le corps et le texte est long — la règle s'abstient alors.
_EMAIL_DANS_CORPS_RE = re.compile(r"[\w.+%-]+@[\w.-]+\.[a-z]{2,}", re.IGNORECASE)
_ANNONCE_MAX_CHARS = 600


def _nouvelle_adresse_annoncee(corps: str, expediteur: str | None) -> str | None:
    """Renvoie la nouvelle adresse citée, ou None.

    Vrai quand le corps cite l'adresse de l'expéditeur ET une autre adresse.
    Volontairement muet sur les messages longs (voir ci-dessus).
    """
    if not corps or not expediteur or len(corps) > _ANNONCE_MAX_CHARS:
        return None
    citees = [e.lower() for e in _EMAIL_DANS_CORPS_RE.findall(corps)]
    src = expediteur.strip().lower()
    if src not in citees:
        return None
    autres = [e for e in citees if e != src]
    return autres[0] if autres else None


def _arret_sans_relais(corps: str, expediteur: str | None, sujet: str = "") -> bool:
    """Vrai si le message demande l'arrêt (STOP, « ne plus m'écrire »…) sans
    donner d'autre adresse où écrire (revue du 02/12, colmaté le 22/12).

    « Cette adresse n'est plus consultée, merci de ne plus nous écrire » était
    tu comme un changement d'adresse : le statut ne bougeait pas, et sans
    nouvelle adresse Lead Finder n'avait rien à basculer. La demande d'arrêt
    n'était donc jamais appliquée. Quand une autre adresse est donnée, rien ne
    change : Lead Finder réinscrit la nouvelle puis désinscrit l'ancienne.
    """
    if not is_stop_signal(corps or "", sujet or ""):
        return False
    src = (expediteur or "").strip().lower()
    return not any(e.lower() != src for e in _EMAIL_DANS_CORPS_RE.findall(corps or ""))


# LA DATE QUE LE PROSPECT DONNE LUI-MÊME (Rudy 16/11).
# « Les éléments que j'attendais ne sont pas encore disponibles. Je pense, 1er
# trimestre 2027. » (Eric Edouard). Le classifieur lisait déjà cette date dans
# `recontact_datetime` — personne ne s'en servait, et le moteur de relance ne
# pouvait pas rattraper le coup : il refuse de relancer un fil dont le DERNIER
# message est une réponse du prospect. Celui qui dit quand le rappeler était
# donc précisément celui qu'on ne rappelait jamais.
_RELANCE_MAX_JOURS = 1095  # 3 ans : au-delà, c'est une date mal lue.


def _date_relance(valeur: str | None, maintenant: datetime) -> str | None:
    """Normalise la date dite par le prospect en AAAA-MM-JJ, ou None.

    Refuse le passé (une date déjà échue n'est pas un rendez-vous) et les
    dates absurdes, qui trahissent une lecture ratée plutôt qu'une intention.
    """
    jour = str(valeur or "")[:10]
    if len(jour) != 10:
        return None
    try:
        d = datetime.strptime(jour, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    ecart = (d - maintenant).days
    if ecart < 1 or ecart > _RELANCE_MAX_JOURS:
        return None
    return jour

# RÉPONDEUR RECONNU AU DÉLAI (Rudy 11/11) : long ET immédiat. Les deux ensemble,
# jamais l'un sans l'autre — un humain qui répond en trois minutes répond court,
# un message long met des heures à s'écrire. Réglables sans redéploiement.
_AUTO_MIN_CHARS = int(os.environ.get("AUTO_REPLY_MIN_CHARS", "400"))
_AUTO_MAX_DELAY_S = float(os.environ.get("AUTO_REPLY_MAX_DELAY_S", "300"))
# RÉPONSE INSTANTANÉE (Rudy 01/12, cas d'une agence : « I am no longer working
# at …, please contact … + cc … », arrivé TROIS SECONDES après notre envoi).
# Remonté en alerte « demande d'infos » : trop court pour la règle du délai
# (206 caractères, elle en exige 400) et tourné autrement que les formules de
# départ connues (« no longer workING at »). Sixième rattrapage de vocabulaire
# évité : en moins de trente secondes, personne n'a reçu, ouvert, lu et
# répondu à un email qu'il n'attendait pas. C'est une machine, quelle que soit
# la longueur. On ne l'applique qu'à la PREMIÈRE réponse du fil : au milieu
# d'un échange en direct, un humain peut très bien répondre en vingt secondes.
_AUTO_INSTANT_S = float(os.environ.get("AUTO_REPLY_INSTANT_S", "30"))


def _reponse_instantanee(thread, reply) -> float | None:
    """Délai (secondes) si `reply` est la première réponse du fil et suit notre
    dernier envoi de moins de _AUTO_INSTANT_S ; None sinon."""
    try:
        fil = list(thread or [])
        if any(m.type == "Reply" and m.created_at < reply.created_at
               and m.message_id != reply.message_id for m in fil):
            return None
        envois = [m.created_at for m in fil
                  if m.type in ("Sent", "SentManual") and m.created_at <= reply.created_at]
        if not envois:
            return None
        delai = (reply.created_at - max(envois)).total_seconds()
        return delai if 0 <= delai <= _AUTO_INSTANT_S else None
    except Exception:  # noqa: BLE001
        return None

# PORTE OUVERTE (Rudy 13/10) : le prospect propose, demande ou questionne — il
# attend une suite. Sert à filtrer les « Interested » de ManyReach, dont le
# statut est bruité : un refus net (« je ne travaille qu'en local, j'ai déjà de
# nombreuses demandes ») n'a rien à faire dans les alertes, alors qu'une
# contre-proposition (« je serais ravi d'échanger ») si. On exige donc un signal
# de suite, pas la seule étiquette de ManyReach.
# MODÈLE DE CLÔTURE DÉJÀ ENVOYÉ (Rudy 13/10, cas Coshéa Intérieurs). Première
# phrase des modèles de refus (WC et Cmaclim) — cf. src/fixed_replies.py. Sert à
# reconnaître, dans le fil, que le bot a DÉJÀ clôturé poliment la conversation.
# Plusieurs marqueurs, car le prompt AUTORISE le drafter à varier l'ouverture
# (« Entendu », « Bien reçu »…) : se fier à la seule phrase « C'est noté » raterait
# les variantes rédigées par l'IA. Les DEUX outils, eux, sont obligatoires et
# toujours cités ensemble — c'est la signature la plus stable du modèle.
_CLOSURE_MARK_RE = re.compile(
    r"(c[’']est not[ée],?\s*merci d[’']avoir pris le temps de (nous )?r[ée]pondre"
    r"|auriez-vous en t[êe]te un ou des contacts"
    r"|growpulser\.com[\s\S]{0,400}growposter\.com)",
    re.IGNORECASE)


def _closure_already_sent(thread, before) -> bool:
    """True si le modèle de refus est déjà parti dans ce fil avant `before`.

    Le modèle se termine par « Auriez-vous en tête un ou des contacts qui
    rencontrent ces problématiques ? ». Un prospect qui répond APRÈS répond à
    CETTE question : lui renvoyer le même modèle est un bug (c'est arrivé), et
    le classer « mauvaise personne » parce qu'il cite des noms en est un autre.
    """
    for _m in (thread or []):
        if getattr(_m, "type", "") not in ("Sent", "SentManual"):
            continue
        if before is not None and _m.created_at >= before:
            continue
        if _CLOSURE_MARK_RE.search(_strip_html(_m.body or "")):
            return True
    return False


# Signes d'ouverture que _OPEN_DOOR_RE ne couvre pas (Rudy 14/11).
_OUVERTURE_RE = re.compile(
    r"(?i)(\boui\b|\bok pour\b|volontiers|je veux bien|je souhaite|curieu(x|se)"
    r"|tombe à pic|tombe a pic|à la recherche|a la recherche|int[ée]ress[ée]e? par"
    r"|contactez|me contacter|nous contacter|combien|\bprix\b|\b\d{1,2} ?h ?\d{0,2}\b"
    r"|\b(lundi|mardi|mercredi|jeudi|vendredi|samedi)\b|\b0[1-9](?:[ .]?\d\d){4}\b)"
)

_OPEN_DOOR_RE = re.compile(
    r"(\?"                                   # une question posée
    r"|[ée]chang(er|eons|erions)"
    r"|discut(er|ons|erions)"
    r"|(vous |me |nous )?(rappel|appel)(er|ez|le|lerai|lez)"
    r"|rendez-?vous|rdv|visio|t[ée]l[ée]phon"
    r"|disponibilit|cr[ée]neau"
    r"|en savoir plus|plus d'(infos|informations)|pr[ée]cisions"
    # « proposition » est volontairement absent : « merci pour votre proposition,
    # mais… » est une formule de REFUS, pas une ouverture.
    r"|tarif|devis|partenariat|collaborat"
    r"|envoyez-?(moi|nous)|adress(er|ez)[- ]?(moi|nous)?|transmettez"
    r"|faites?[- ](moi|nous) parvenir|faire parvenir"
    r"|plaquette|brochure|documentation|catalogue|pr[ée]sentation"
    r"|recontact|reprendr(ons|ai|a) contact"
    r"|je suis int[ée]ress|nous sommes int[ée]ress|[çc]a m'int[ée]resse"
    # ACCROCHE DU MODÈLE (Rudy 16/10) : le modèle de clôture se termine désormais
    # par « voudriez-vous voir ce que cela pourrait donner ? ». Les « oui » à
    # CETTE question sont des PISTES, pas de la politesse — sans ces marqueurs,
    # la règle du fil clôturé les ferait taire.
    r"|je veux bien|volontiers|avec plaisir|pourquoi pas"
    r"|curieu(x|se)|montrez|faites[- ]moi voir"
    r"|voir ce que (ça|cela|cel[àa])"
    r"|^\s*oui\b"
    r")", re.IGNORECASE | re.MULTILINE)
# … et le cold mail proposait bien cette convention (sinon un « 1 » isolé ne veut
# rien dire et suit le chemin normal).
_OPTIONS_CONVENTION_RE = re.compile(
    r"r[ée]pondez\s*(?:simplement\s*)?[«\"']?\s*1"
    r"|\b1\s*[=:-]\s*pas\s+int[ée]ress"
    r"|\b1\s*[=:-].{0,40}\b2\s*[=:-]",
    re.IGNORECASE,
)


def send_status_from_results(results, send_held=False, auto_send=False, dry_run=False):
    """Statut d'envoi DÉDUIT DU RÉSULTAT RÉEL, jamais de l'intention.

    Renvoie (status_texte, sent_ok). Avant le fix du 26/08, le dashboard affichait
    "Répondu" dès que le bot AVAIT L'INTENTION d'envoyer (plan.auto_send) — donc
    même quand un garde-fou anti-doublon avait bloqué l'envoi. Résultat : le bot
    affirmait avoir répondu à des prospects qui n'avaient rien reçu (nine.traiteur).
    """
    res = [str(r) for r in (results or [])]
    sent_ok = any("[ENVOYÉ" in r for r in res)
    blocked = any(("[DÉJÀ RÉPONDU]" in r) or ("[DUPLICATE-LOCK]" in r) for r in res)
    if sent_ok:
        return "envoyé", True
    if send_held:
        return "gardé (hors heures)", False
    if blocked:
        return "⚠️ NON envoyé (anti-doublon : déjà répondu / envoi concurrent)", False
    if auto_send and not dry_run:
        return "⚠️ NON envoyé (l'envoi n'a pas abouti)", False
    return "à relire", False


def load_settings(path: Path) -> dict:
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_style_guide(training_path: Path) -> str:
    """Load training_examples.md as a single string passed to the drafter.

    The drafter parses voice, entity signatures, backup links, and training
    pairs from this content directly — no Python-side section extraction. This
    means the user can edit the doc freely without breaking anything.
    """
    if not training_path.exists():
        return ""
    return training_path.read_text(encoding="utf-8")


def _short(s: str, n: int = 180) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _interleave_fresh(by_recent: list) -> list:
    """Alterne la plus RECENTE et la plus ANCIENNE de la fenêtre fraîche.

    « Plus récent d'abord » protégeait les réponses du moment mais affamait les
    autres : un lead arrivé à 9h52 repassait derrière chaque nouvelle réponse et
    n'a été traité qu'à 18h (école Château Gombert, 05/10). En alternant, les
    deux extrémités de la file avancent et aucune ne peut stagner.
    """
    out: list = []
    i, j = 0, len(by_recent) - 1
    while i <= j:
        out.append(by_recent[i])
        i += 1
        if i <= j:
            out.append(by_recent[j])
            j -= 1
    return out


def _alert_context(mr, prospect, thread, reply) -> dict:
    """Champs figés dans l'alerte pour l'email de transfert : conversation
    complète, fiche société/contact, nom de campagne. Ne lève jamais (une alerte
    sans contexte vaut mieux que pas d'alerte)."""
    ctx: dict = {}
    try:
        ctx["history"] = build_history(thread, reply)
    except Exception as e:  # noqa: BLE001
        print(f"  !! historique alerte : {e}")
    if prospect is not None:
        raw = prospect.raw or {}
        ctx["company"] = prospect.company or ""
        ctx["industry"] = prospect.industry or ""
        ctx["job"] = prospect.job_position or ""
        ctx["city"] = str(raw.get("city") or "")
        ctx["size"] = str(raw.get("companySize") or "")
        # Prénom/nom réels seulement (certaines listes y stockent des dates).
        ctx["pname"] = " ".join(
            x for x in (str(prospect.first_name or ""), str(prospect.last_name or ""))
            if x and not x[:4].isdigit()
        ).strip()
    if reply.campaign_id:
        try:
            data = mr.get_campaign(int(reply.campaign_id))
            name = (data.get("name") if isinstance(data, dict) else "") or ""
            if name:
                ctx["campaign_name"] = name
        except Exception:  # noqa: BLE001
            pass
    return ctx


def load_processed_ids(processed_file: Path) -> set[str]:
    if not processed_file.exists():
        return set()
    return {
        line.strip()
        for line in processed_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    }


def append_processed_id(processed_file: Path, message_id: str) -> None:
    processed_file.parent.mkdir(parents=True, exist_ok=True)
    with processed_file.open("a", encoding="utf-8") as f:
        f.write(f"{message_id}\n")


def main() -> int:
    load_dotenv()

    parser = argparse.ArgumentParser(
        description="Process ManyReach replies: classify, draft, tag, optionally send.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent(__doc__ or ""),
    )
    parser.add_argument("--limit", type=int, default=None, help="Max replies to process")
    parser.add_argument(
        "--space",
        default=None,
        help=(
            "Traite un ESPACE secondaire (workspace ManyReach) au lieu du compte "
            "principal. La valeur est l'id du compte dans le dashboard ; la cle "
            "est lue dans MANYREACH_API_KEY_<ID>. Toutes les reponses trouvees "
            "sont attribuees a ce compte (un workspace = un client)."
        ),
    )
    parser.add_argument("--campaign", type=int, default=None, help="Filter to one campaign ID")
    parser.add_argument(
        "--no-dry-run",
        action="store_true",
        help="Actually execute writes to ManyReach (default: dry-run only)",
    )
    parser.add_argument(
        "--settings",
        type=Path,
        default=PROJECT_ROOT / "config" / "settings.yaml",
    )
    parser.add_argument(
        "--training",
        type=Path,
        default=PROJECT_ROOT / "training_examples.md",
    )
    parser.add_argument(
        "--reprocess",
        action="store_true",
        help="Ignore the processed-messages list and re-classify everything",
    )
    parser.add_argument(
        "--since-days",
        type=int,
        default=14,
        help="Only consider replies received in the last N days (default: 14)",
    )
    parser.add_argument(
        "--important-only",
        action="store_true",
        help=(
            "Only process replies ManyReach tagged as important "
            "(Interested, MeetingBooked, MaybeLater, Neutral, CollegueReplied) — "
            "skips all the bounce/auto-reply/MailInBlack noise."
        ),
    )
    parser.add_argument(
        "--only-email",
        type=str,
        default=None,
        help=(
            "TEST CONTRÔLÉ : ne traite QUE les replies de cette adresse, et "
            "force l'envoi réel de la réponse (à utiliser avec --no-dry-run). "
            "Sert à tester le bot sur UN seul prospect choisi."
        ),
    )
    parser.add_argument(
        "--rattrapage",
        type=str,
        default=None,
        help=(
            "Retraite les replies de cette adresse comme un passage NORMAL "
            "(alerte pour les pistes, réponse auto seulement là où le bot "
            "l'enverrait seul), en levant les filtres qui les avaient écartés "
            "(orphelin, backlog, délai). JAMAIS d'envoi forcé, contrairement à "
            "--only-email. Incident du 12-13/11 (api/rattrapage.py)."
        ),
    )
    parser.add_argument(
        "--ignore-window",
        action="store_true",
        help=(
            "Ignore allowed_hours/allowed_weekdays — envoi immédiat quelle que "
            "soit l'heure. À utiliser pour le bouton 'Lancer maintenant' du "
            "dashboard (Rudy force un passage humain-déclenché)."
        ),
    )
    args = parser.parse_args()
    if args.rattrapage:
        args.only_email = args.rattrapage

    settings = load_settings(args.settings)

    # État cloud (Vercel KV) — no-op si pas de KV configurée (local).
    try:
        from src import kvstore
        if kvstore.kv_available():
            if not kvstore.is_enabled():
                print("Bot EN PAUSE (bouton dashboard) — rien à faire.")
                return 0
            # Réglages édités via le dashboard : overlay sur settings.yaml
            overrides = kvstore.get_settings_overrides()
            for k, v in overrides.items():
                if isinstance(v, dict) and isinstance(settings.get(k), dict):
                    settings[k].update(v)
                else:
                    settings[k] = v
    except Exception as _e:
        print(f"(KV non disponible : {_e})")
        kvstore = None  # type: ignore

    dry_run = not args.no_dry_run
    limit = args.limit if args.limit is not None else settings.get("limit_per_run")
    campaign_id = args.campaign or settings.get("campaign_filter")
    if isinstance(campaign_id, list):
        campaign_id = campaign_id[0] if campaign_id else None

    min_conf = float(settings.get("min_autosend_confidence", 0.92))
    silent_on_not_interested = bool(settings.get("silent_on_not_interested", True))

    style_guide = load_style_guide(args.training)

    # Multi-clients : liste des comptes clients (vide = mode mono-client legacy,
    # comportement 100% inchangé). Chargée depuis KV, éditée via le dashboard.
    clients_list: list[dict] = []
    try:
        if kvstore is not None and kvstore.kv_available():
            clients_list = kvstore.get_clients()
    except Exception:  # noqa: BLE001
        clients_list = []
    # Un ESPACE sans compte = réponses non rattachées, alertes rangées dans le
    # fourre-tout, pas de modèle dédié → on crée le compte manquant (Rudy 29/09,
    # ajout de Laeris). Bloc séparé : un échec ici ne doit pas vider clients_list.
    try:
        if (kvstore is not None and kvstore.kv_available()
                # Comptes illisibles (coupure) : surtout ne pas les recréer.
                and not kvstore.illisible(kvstore.CLIENTS_KEY)):
            from src.manyreach import workspace_api_keys as _wak
            clients_list, _new_clients = _clients.ensure_space_clients(
                clients_list, _wak().keys()
            )
            if _new_clients:
                kvstore.set_clients(clients_list)
                print("  >> Compte créé pour un espace qui n'en avait pas")
    except Exception as _e:  # noqa: BLE001
        print(f"  !! création compte espace : {_e}")

    # ESPACE (workspace ManyReach) : donnees ET cle API totalement separees.
    # Sans --space on garde EXACTEMENT le comportement d'avant (compte principal,
    # cle MANYREACH_API_KEY). Avec --space, on bascule sur la cle de l'espace et
    # on force l'attribution au client correspondant.
    space_id = (getattr(args, "space", None) or "").strip().lower() or None
    space_key = None
    if space_id:
        from src.manyreach import workspace_api_keys
        space_key = workspace_api_keys().get(space_id)
        if not space_key:
            print(
                f"!! Espace '{space_id}' ignore : aucune variable "
                f"MANYREACH_API_KEY_{space_id.upper().replace('-', '_')} definie."
            )
            return 0

    def _pid(message_id: str) -> str:
        """Cle d'idempotence. Les ids de message sont propres a chaque workspace
        et peuvent donc se repeter d'un espace a l'autre : on prefixe pour qu'un
        reply de l'espace A ne masque jamais un reply de l'espace B."""
        return f"{space_id}:{message_id}" if space_id else message_id

    # LOG_DIR env permet d'écrire ailleurs (ex. /tmp sur Vercel, FS read-only).
    log_dir_env = os.environ.get("LOG_DIR")
    logs_dir = Path(log_dir_env) if log_dir_env else PROJECT_ROOT / settings.get("logs", {}).get("dir", "logs")
    logs_dir.mkdir(parents=True, exist_ok=True)
    run_ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    log_file = logs_dir / f"run_{run_ts}.jsonl"
    processed_file = logs_dir / "processed_messages.txt"
    # Sur Vercel /tmp est éphémère ET partagé entre invocations d'une instance
    # warm → le cache pollue à l'infini sans persistance fiable. On le désactive
    # complètement : la SEULE source d'idempotence sur Vercel = la thread
    # ManyReach (Sent/SentManual après le Reply). Plus de pollution.
    on_vercel_tmp = str(processed_file).startswith("/tmp")
    if args.reprocess or on_vercel_tmp:
        processed_ids = set()
    else:
        processed_ids = load_processed_ids(processed_file)

    since = datetime.now(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    since = since.fromordinal(since.toordinal() - args.since_days).replace(tzinfo=timezone.utc)

    from src.manyreach import ManyReachClient as _MRC
    confirmed_statuses = _MRC.IMPORTANT_STATUSES if args.important_only else None

    print(f"\n=== ManyReach Reply Bot — {'DRY-RUN' if dry_run else 'LIVE'} mode ===")
    print(f"Project root: {PROJECT_ROOT}")
    print(f"Logs: {log_file}")
    print(f"Since: {since.isoformat()}  Limit: {limit}  Campaign filter: {campaign_id}")
    if confirmed_statuses:
        print(f"Filtre: IMPORTANT uniquement ({', '.join(confirmed_statuses)})")
    print(f"Already-processed message IDs: {len(processed_ids)}")
    print()

    _models = settings.get("models", {}) or {}
    classifier = Classifier(model=_models["classifier"]) if _models.get("classifier") else Classifier()
    _drafter_kwargs = {}
    if _models.get("drafter"):
        _drafter_kwargs["model"] = _models["drafter"]
    if _models.get("drafter_simple"):
        _drafter_kwargs["simple_model"] = _models["drafter_simple"]
    drafter = Drafter(**_drafter_kwargs)
    tag_cache: dict[str, int] = {}

    # --- Anti-grillage / timing guardrails ---
    send_cfg = settings.get("sending", {}) or {}
    backlog_cutoff = None
    _since = send_cfg.get("process_replies_since")
    if _since:
        try:
            backlog_cutoff = datetime.fromisoformat(_since)
        except ValueError:
            print(f"  !! process_replies_since invalide ({_since!r}), ignoré")
    sends_done = 0
    max_sends = int(send_cfg.get("max_sends_per_run", 25))

    def send_window_open(when: datetime) -> bool:
        # --ignore-window force l'ouverture (déclenchement manuel par Rudy).
        if args.ignore_window:
            return True
        hours = send_cfg.get("allowed_hours", [9, 19])
        days = send_cfg.get("allowed_weekdays", [0, 1, 2, 3, 4])
        # IMPORTANT : on raisonne en heure de PARIS, pas en heure serveur. Sur
        # Vercel le serveur tourne en UTC → .astimezone() sans tz donnerait 9-19
        # UTC = 11h-21h Paris (décalage de 2h). On force donc le fuseau configuré.
        tz_name = (settings.get("calendar", {}) or {}).get("timezone", "Europe/Paris")
        try:
            from zoneinfo import ZoneInfo
            local = when.astimezone(ZoneInfo(tz_name))
        except Exception:
            local = when.astimezone()
        return local.weekday() in days and hours[0] <= local.hour < hours[1]

    def reply_old_enough(reply, when: datetime) -> bool:
        """Don't reply instantly — a human lets a message age a bit.

        CLOCK SKEW NOTE : l'API ManyReach renvoie parfois des timestamps en
        avance de plusieurs heures par rapport au vrai UTC (constaté +6/+7h).
        Si (when - reply.created_at) est NÉGATIF, c'est ce cas ; le reply
        est en réalité déjà ancien côté monde réel. On le considère donc
        comme suffisamment vieux pour être traité — sinon TOUS les replies
        récents seraient bloqués indéfiniment ('trop récent' à chaque cron),
        ce qui paralyse le bot.
        """
        min_age = int(send_cfg.get("min_reply_age_minutes", 0))
        jitter = int(send_cfg.get("max_reply_age_jitter_minutes", 0))
        if min_age <= 0 and jitter <= 0:
            return True
        delta = (when - reply.created_at).total_seconds()
        if delta < 0:
            # Clock skew côté MR → on bypass le check d'âge minimum.
            return True
        # Deterministic per-message jitter so the threshold is stable across runs
        # hash() est randomise a CHAQUE processus : le seuil changeait donc d'un
        # run a l'autre, contrairement a ce que promet le commentaire ci-dessus.
        # crc32 est stable, donc le seuil d'un message ne bouge plus.
        extra = (zlib.crc32(reply.message_id.encode()) % (jitter + 1)) if jitter > 0 else 0
        return delta >= (min_age + extra) * 60

    processed_count = 0          # total iterations (pour stats)
    heavy_count = 0              # iterations "lourdes" (draft+send) — c'est ELLES qui consomment le quota
    skipped_count = 0
    error_count = 0
    mailinblack_pending: list[dict] = []

    # BUDGET DE TEMPS strict. Cron-job.org coupe à 30s, Vercel à 60s.
    # Défaut 22s pour les passages cron-job.org (laisse 8s pour le finalize
    # KV + set_last_run). Le bouton "Lancer maintenant" passe 50s via env
    # var (il a 60s côté Vercel).
    run_budget_s = float(os.environ.get("RUN_BUDGET_SECONDS", "22"))
    run_start_ts = time.time()
    def _time_left() -> float:
        return run_budget_s - (time.time() - run_start_ts)

    def _mark_done(message_id: str) -> None:
        """Marque un reply comme TERMINÉ : fichier local (dev) + KV persistant
        (prod Vercel, survit aux cold starts → plus de famine, plus de re-fetch).
        Inerte en dry-run (zéro effet de bord)."""
        if dry_run:
            return
        append_processed_id(processed_file, _pid(message_id))
        if kvstore is not None and kvstore.kv_available():
            try:
                kvstore.mark_kv_processed(_pid(message_id))
            except Exception:  # noqa: BLE001
                pass

    if args.only_email:
        print(f">>> MODE {'RATTRAPAGE' if args.rattrapage else 'TEST CONTRÔLÉ'} : uniquement {args.only_email}"
              f"{'' if args.rattrapage else ' (envoi forcé si --no-dry-run)'}")
        confirmed_statuses = None  # ignore status filter, target the email directly

    with ManyReachClient(api_key=space_key) as mr, log_file.open("w", encoding="utf-8") as logf:
        # FIFO ANTI-FAMINE : on matérialise les replies et on les trie du PLUS
        # ANCIEN au plus récent. Ainsi un reply arrivé hier soir (différé hors
        # fenêtre) passe AVANT les frais du matin → plus jamais de starvation.
        # (Le tri sur ~quelques centaines d'items de metadata est instantané.)
        _replies = []
        _seen_mids: set[str] = set()
        _lead_mids: set[str] = set()
        _status_mids: dict[str, set[str]] = {}   # statut ManyReach -> ids de reply

        def _collect(gen, status: str = "", mark_lead: bool = False) -> int:
            """Ajoute les replies du générateur, sans doublon. `status` = statut
            ManyReach du feed d'où ils viennent (vide pour le listing par récence)."""
            added = 0
            for _r in gen:
                _k = _pid(_r.message_id)
                if status:
                    _status_mids.setdefault(status, set()).add(_k)
                if mark_lead:
                    _lead_mids.add(_k)
                if _k in _seen_mids:
                    continue
                _seen_mids.add(_k)
                _replies.append(_r)
                added += 1
            return added

        # BALAYAGE PAR STATUT (Rudy 08/10) — AVANT le listing par récence.
        #
        # Le listing par récence rend les N×100 replies les plus RÉCENTS, tous
        # types confondus. Le 08/10 il arrivait ~115 réponses/h (orage de bounces
        # SpamHaus/Abusix sur les expéditeurs OVH) pour une capacité de 1-2
        # itérations lourdes par passage : la file contenait ~800 entrées quasi
        # toutes « fraîches », et l'alternance récente/ancienne n'atteignait
        # jamais le MILIEU. Deux leads (11h48 « pouvons-nous échanger ? » et
        # 11h51 « Demain 11h ? ») n'ont donc jamais été traités : ni réponse, ni
        # alerte, ni trace.
        #
        # Les feeds ManyReach filtrés par confirmedStatus sont minuscules et sans
        # aucun bounce : une page de 100 = 13 jours d'« Interested », 7 semaines
        # de « MaybeLater », la totalité des « Neutral ». On les balaie donc à
        # chaque passage (1 appel par statut, ~0,2 s) : aucun lead ne peut plus
        # être chassé de la file, quelle que soit la volumétrie de bounces. Le
        # listing par récence reste utile derrière, pour les réponses que
        # ManyReach n'a pas encore classées.
        if not args.only_email and not confirmed_statuses:
            for _st in _MRC.LEAD_STATUSES + _MRC.NEGATIVE_STATUSES:
                try:
                    _n = _collect(
                        mr.list_replies(
                            campaign_id=campaign_id,
                            since=since,
                            confirmed_statuses=(_st,),
                            max_per_status=100,
                        ),
                        status=_st,
                        mark_lead=(_st in _MRC.LEAD_STATUSES),
                    )
                    print(f"  ⊕ balayage {_st} : {_n} nouvelle(s) reponse(s)")
                except Exception as _e:  # noqa: BLE001
                    print(f"  !! balayage {_st} interrompu ({_e})")

        try:
            _collect(mr.list_replies(
                campaign_id=campaign_id,
                since=since,
                confirmed_statuses=confirmed_statuses,
                email_from=args.only_email,
            ))
        except Exception as _e:  # noqa: BLE001
            # 429 ou autre pendant la pagination → on garde ce qu'on a déjà
            # récupéré et on traite quand même (le reste passera au prochain run).
            print(f"  !! Listing interrompu ({_e}) — on traite les {len(_replies)} déjà récupérés")
        _replies.sort(key=lambda r: r.created_at)  # oldest first
        # PRÉ-FILTRE GROUPÉ : un seul MGET KV pour écarter tous les déjà-traités,
        # au lieu d'un GET par reply dans la boucle (~200 round-trips = ~20s).
        if (
            not args.reprocess
            and not args.only_email
            and kvstore is not None
            and kvstore.kv_available()
            and _replies
        ):
            _done = kvstore.filter_processed([_pid(r.message_id) for r in _replies])
            if _done:
                _replies = [r for r in _replies if _pid(r.message_id) not in _done]
            print(f"  {len(_done)} déjà traités (skip groupé), {len(_replies)} à examiner")
        # PRIORITE AU FRAIS (07/09) — la file part du plus ancien pour que rien
        # ne meure de faim. Mais apres la panne de credits des 04-06/09, le
        # backlog pesait des MILLIERS de reponses, essentiellement des negatifs.
        # Resultat observe : le bot drainait le backlog (24 envois auto dans la
        # matinee) pendant que les reponses CHAUDES du jour n'etaient jamais
        # atteintes — 0 alerte, alors qu'un « pouvez-vous m'indiquer vos tarifs »
        # attendait depuis 10 minutes. Remonter UNE seule ligne ne suffisait pas.
        #
        # On traite donc D'ABORD tout ce qui est arrive dans les FRESH_WINDOW_H
        # dernieres heures (dans l'ordre d'arrivee), PUIS le backlog avec le
        # temps restant. Le volume frais (~4-5 reponses/h) est tres inferieur a
        # la capacite (12 passages/h), donc le backlog continue de drainer.
        # Mesure du 09/09 : 533 reponses arrivees dans les 8 h de la fenetre,
        # pour une capacite d'environ 36/h. Trier le frais du PLUS ANCIEN au plus
        # recent mettait donc une reponse de 15h07 derriere 500 autres — elle
        # n'etait toujours pas traitee 1 h 30 plus tard (cas signales par Rudy :
        # julien.lopesdelima, laurelyne@yogaetarchi, barbarafouillet).
        #
        # Dans la fenetre fraiche on prend donc la PLUS RECENTE d'abord : c'est
        # celle dont un humain attend une reponse maintenant. Le backlog (au-dela
        # de la fenetre) reste trie du plus ancien, et une reponse fraiche non
        # traitee y bascule en vieillissant — donc rien ne peut mourir de faim.
        # LEADS D'ABORD (Rudy 08/10) : les replies remontés par le balayage
        # « leads » passent devant tout le reste. Un négatif de plus ou de moins
        # dans la journée ne change rien ; un « Demain 11h ? » qui attend, oui.
        # Eux aussi en alternance récente/ancienne : les deux bouts avancent.
        # PISTES REPÉRÉES AU TEXTE (Rudy 19/10, espace Laeris).
        # Le balayage par statut ne protège les leads que si ManyReach classe les
        # réponses. Dans Laeris il n'en classe AUCUNE : sur 954 réponses,
        # Interested = 0 et Neutral = 0. La file n'était donc triée que par
        # fraîcheur — et noyée sous les avis de non-remise des expéditeurs
        # bloqués. Un « je veux bien votre plaquette » attendait derrière des
        # centaines de bounces, avec une seule itération lourde par passage.
        # On repère donc les pistes sur le TEXTE du reply, déjà présent dans la
        # liste : zéro appel API, et ça marche sans l'aide de ManyReach.
        for _r in _replies:
            _k = _pid(_r.message_id)
            if _k in _lead_mids:
                continue
            try:
                if is_bounce_or_auto(_r):
                    continue
                # DANS UN ESPACE : toute réponse humaine est prioritaire, sans
                # condition (Rudy 19/10, cas animation.vablc). « Vous pouvez nous
                # adresser votre plaquette » est une demande limpide, mais aucun
                # mot-clé ne la reconnaissait — elle est restée 30 min derrière
                # des centaines d'avis de non-remise. Faire dépendre une piste
                # d'une liste de mots est perdu d'avance ; un espace reçoit si
                # peu de vraies réponses (20 sur 600 chez Laeris) qu'on peut
                # toutes les traiter en priorité, sans trier.
                if space_id:
                    _lead_mids.add(_k)
                    continue
                _txt = _trim_quoted_history(_strip_html(_r.body or ""))[:800]
                if _txt and _OPEN_DOOR_RE.search(_txt):
                    _lead_mids.add(_k)
            except Exception:  # noqa: BLE001
                continue

        _lead_queue: list = []
        if _lead_mids:
            _lead_queue = _interleave_fresh(sorted(
                [r for r in _replies if _pid(r.message_id) in _lead_mids],
                key=lambda r: r.created_at, reverse=True,
            ))
            if _lead_queue:
                _replies = [r for r in _replies
                            if _pid(r.message_id) not in _lead_mids]
                print(f"  ★ {len(_lead_queue)} lead(s) en tete de file")

        _FRESH_WINDOW_H = float(os.environ.get("FRESH_WINDOW_H", "8"))
        if _replies:
            _cut = datetime.now(timezone.utc) - timedelta(hours=_FRESH_WINDOW_H)
            _by_recent = sorted(
                [r for r in _replies if r.created_at >= _cut],
                key=lambda r: r.created_at, reverse=True,
            )
            # ALTERNANCE RECENTE / PLUS ANCIENNE DU FRAIS (Rudy 05/10, cas ecole
            # Chateau Gombert). Le « plus recent d'abord » protegeait les reponses
            # du moment, mais AFFAMAIT les autres : un lead arrive a 9h52 est
            # repasse derriere chaque nouvelle reponse et n'a ete traite qu'a 18h.
            # On prend donc alternativement la plus recente et la plus ancienne de
            # la fenetre : les deux extremites avancent, aucune ne peut stagner.
            _fresh = _interleave_fresh(_by_recent)
            _old = [r for r in _replies if r.created_at < _cut]  # deja du plus ancien
            if _fresh:
                print(
                    f"  ↑ priorite au frais : {len(_fresh)} reponse(s) de moins de "
                    f"{_FRESH_WINDOW_H:.0f} h, en alternance recente/ancienne, "
                    f"puis {len(_old)} en attente"
                )
            _replies = _fresh + _old
        _replies = _lead_queue + _replies
        print(f"Replies en file (fenêtre {args.since_days}j) : {len(_replies)}")
        # === TRAITEMENT D'UNE REPONSE (corps extrait tel quel de la boucle) ===
        # Seuls les 'continue' de niveau boucle sont devenus des 'return' ; les
        # 'break' des boucles INTERNES sont inchanges. Les compteurs restent
        # partages via nonlocal (ce sont des compteurs d'affichage/quota).
        def _process_one(reply):
            nonlocal processed_count, skipped_count, heavy_count, clients_list, sends_done, error_count
            if _pid(reply.message_id) in processed_ids:
                skipped_count += 1
                return
            # (Le pré-filtre groupé MGET ci-dessus a déjà écarté les déjà-traités
            # → plus besoin d'un GET KV par reply ici.)
            # RATTRAPAGE (13/11) : on ne reprend que ce que le bot a PERDU —
            # jamais vu, ou classé « orphelin » (le bug du 429) — et les refus
            # nets restés sans réponse (désormais auto-traités). Une réponse déjà
            # remontée en alerte n'est pas retraitée : pas d'alerte en double.
            if args.rattrapage and kvstore is not None and kvstore.kv_available():
                _deja = kvstore.is_kv_processed(_pid(reply.message_id))
                _orph = bool(kvstore._cmd(
                    "GET", f"bot:orphan_sent_email:{(reply.from_email or '').lower().strip()}"))
                if _deja and not _orph:
                    _q = quick_intent(
                        _trim_quoted_history(_strip_html(reply.body or "")).strip(),
                        reply.subject)
                    if _q != "not_interested_polite":
                        print("  >> Rattrapage : déjà traité (alerte ou réponse) — skip")
                        skipped_count += 1
                        return

            print("─" * 80)
            print(f"REPLY  from={reply.from_email}  campaign={reply.campaign_id}")
            print(f"  Subject: {_short(reply.subject)}")
            print(f"  When:    {reply.created_at.isoformat()}")
            print(f"  Snippet: {_short(reply.body, 220)}")

            log_entry: dict = {
                "messageId": reply.message_id,
                "from": reply.from_email,
                "subject": reply.subject,
                "createdAt": reply.created_at.isoformat(),
                "campaignId": reply.campaign_id,
            }

            now_utc = datetime.now(timezone.utc)

            # NOTE : l'ancien filtre "reply sans campaignId → spam" a été RETIRÉ
            # (2026-06-15). Il était DANGEREUX : si le listing ManyReach renvoie
            # un campaignId vide pour un reply LÉGITIME (ça arrive), le reply
            # était tué ET marqué traité définitivement → négatifs jamais
            # répondus, alertes jamais remontées. Le spam externe pur (ex.
            # michael.brandl, scrapé sur des variantes du nom de Rudy) est de
            # toute façon attrapé plus bas par le check ORPHAN (prospect
            # introuvable dans ManyReach) → skip silencieux sans risque.

            # PROTECTION BACKLOG : ignorer les replies antérieurs à la mise en route
            if backlog_cutoff and reply.created_at < backlog_cutoff and not args.only_email:
                print("  >> Antérieur à la date de mise en route — ignoré (backlog)")
                skipped_count += 1
                return

            # === PRÉ-SKIP CHEAP : reply déjà 'gardé' la nuit ET fenêtre toujours
            # fermée → on saute AVANT même de payer find_prospect + classifier.
            # Économie majeure de tokens Haiku quand le backlog nocturne s'accumule.
            # Quand la fenêtre s'ouvre, send_window_open=True → cette branche est
            # ignorée → traitement complet redémarre normalement.
            if (
                not args.only_email
                and not args.reprocess
                and not send_window_open(now_utc)
                and kvstore is not None
                and kvstore.kv_available()
                and kvstore.peek_held_seen(reply.message_id)
            ):
                print("  >> Reply déjà gardé, fenêtre toujours fermée → skip (0 token)")
                processed_count += 1
                return

            # ANTI-RÉPONSE-INSTANTANÉE : laisser le reply "vieillir" un peu
            if not args.only_email and not reply_old_enough(reply, now_utc):
                print("  >> Reply trop récent — traité à un prochain run (timing humain)")
                skipped_count += 1
                return

            try:
                # Pre-filter 1: challenge antispam MailInBlack & co (AVANT le
                # check bounce — un challenge n'est PAS un bounce, le prospect
                # est joignable dès que Rudy clique la validation).
                challenge_filter = detect_antispam_challenge(reply)
                if challenge_filter:
                    print(f"  >> Pre-filter: challenge {challenge_filter} — clic manuel requis")
                    validation_url = extract_challenge_url(reply)
                    prospect = None
                    try:
                        prospect = mr.find_prospect_by_email(reply.from_email)
                    except Exception:
                        pass  # le 'from' du challenge est la passerelle, pas le prospect
                    plan = plan_mailinblack_actions(
                        reply=reply, prospect=prospect,
                        filter_name=challenge_filter, validation_url=validation_url,
                    )
                    results = execute_plan(plan, reply, mr, dry_run=dry_run, tag_cache=tag_cache)
                    for line in results:
                        print(f"    {line}")
                    mailinblack_pending.append({
                        "challenge_from": reply.from_email,
                        "destination_mailbox": reply.to_email,
                        "subject": reply.subject,
                        "createdAt": reply.created_at.isoformat(),
                        "filter": challenge_filter,
                        "validation_url": validation_url or "",
                    })
                    log_entry["intent"] = "mailinblack_pending"
                    log_entry["confidence"] = 1.0
                    log_entry["actions"] = results
                    log_entry["mailinblack_destination"] = reply.to_email
                    log_entry["challenge_filter"] = challenge_filter
                    log_entry["validation_url"] = validation_url or ""
                    logf.write(json.dumps(log_entry, ensure_ascii=False) + "\n")
                    # → Dashboard (section « Challenges antispam » en bas de page).
                    # Sans ce log_action KV, les challenges n'apparaissaient
                    # JAMAIS sur Vercel (seulement dans le JSONL local).
                    if kvstore is not None and kvstore.kv_available():
                        try:
                            kvstore.log_action({
                                "at": now_utc.isoformat(),
                                # Date d'ARRIVEE du reply (Rudy 16/11) : `at` est l'heure
                                # de TRAITEMENT. Confondre les deux cachait qu'une reponse du
                                # 2 novembre n'etait remontee que le 16.
                                "reply_at": (reply.created_at.isoformat() if reply.created_at else None),
                                "from": reply.from_email,
                                "subject": reply.subject,
                                "intent": "mailinblack_pending",
                                "status": f"challenge {challenge_filter} — validation à cliquer",
                                "challenge_filter": challenge_filter,
                                "validation_url": validation_url or "",
                                "destination_mailbox": reply.to_email,
                                "campaign_id": reply.campaign_id,
                                "reply": "",
                                "response": "",
                            })
                        except Exception:  # noqa: BLE001
                            pass
                    if not dry_run:
                        _mark_done(reply.message_id)
                    processed_count += 1
                    return

                # Pre-filter 2: generic bounces and auto-replies
                if is_bounce_or_auto(reply):
                    print("  >> Pre-filter: bounce or auto-reply — skipping classification")
                    log_entry["intent"] = "bounce_or_auto"
                    log_entry["confidence"] = 1.0
                    log_entry["actions"] = ["skip (pre-filtered bounce)"]
                    logf.write(json.dumps(log_entry, ensure_ascii=False) + "\n")
                    if not dry_run:
                        _mark_done(reply.message_id)
                    processed_count += 1
                    return

                # Try to find the prospect & original outreach for context
                prospect = None
                original_outreach = None
                thread = []
                try:
                    prospect = mr.find_prospect_by_email(reply.from_email)
                except Exception as e:
                    # RECHERCHE RATEE != PROSPECT INCONNU (incident du 12-13/11).
                    # Manyreach refusait par limite de debit (429, quota de 60
                    # requetes/min partage avec la chaine Lead Finder) : prospect
                    # restait None, la reponse passait en « orphan » et etait
                    # marquee traitee pour toujours. Des dizaines de reponses
                    # (« vous offrez quoi ? », « vous pouvez toujours me montrer »)
                    # n'ont ainsi jamais ete ni repondues ni alertees. On ne
                    # conclut donc RIEN d'un echec : on laisse la reponse en file,
                    # le passage suivant (5 min) la reprendra.
                    print(f"  !! find_prospect_by_email failed: {e} — reporte au prochain passage")
                    log_entry["intent"] = "deferred_lookup_failed"
                    log_entry["actions"] = [f"reporte : {e}"]
                    logf.write(json.dumps(log_entry, ensure_ascii=False) + "\n")
                    skipped_count += 1
                    return

                # STATUT TERMINAL : si le prospect est déjà Unsub ou Hostile, on
                # ne retraite pas (le bot l'a déjà géré dans un run précédent OU
                # Rudy l'a fait à la main). Évite les doublons silencieux à
                # chaque cron — important parce que /tmp processed_ids est
                # éphémère sur Vercel.
                # Une demande RGPD passe TOUJOURS (même prospect désinscrit, même
                # expéditeur inconnu) : délai légal d'un mois (Rudy 15/12/2026).
                _legal = is_legal_request(
                    _trim_quoted_history(_strip_html(reply.body or "")), reply.subject or "")
                if _legal:
                    print("  ⚖️ Demande RGPD / juridique détectée — alerte obligatoire")
                if (
                    prospect is not None
                    and (not args.only_email or args.rattrapage)
                    and not args.reprocess
                    and not _legal
                    and prospect.sending_status in ("Unsub", "Hostile")
                ):
                    print(f"  >> Statut terminal ({prospect.sending_status}) — skip silencieux")
                    if not dry_run:
                        _mark_done(reply.message_id)
                    processed_count += 1
                    return

                # ORPHAN REPLY (pas de prospect dans la base ManyReach) : skip
                # systématique. Rudy ne peut rien faire de ces alertes (le lien
                # Unibox ne trouvera pas le prospect → aucune fiche à ouvrir).
                # On marque traité et on sort, sans classifier ni alerter.
                if (
                    prospect is None
                    and not args.only_email
                    and not args.reprocess
                    and not _legal
                ):
                    print(f"  >> Orphan sender {reply.from_email} (pas de prospect MR) — skip silencieux")
                    if kvstore is not None and kvstore.kv_available():
                        try:
                            kvstore.mark_orphan_sent(reply.from_email)
                        except Exception:  # noqa: BLE001
                            pass
                        kvstore.log_action({
                            "at": now_utc.isoformat(),
                            # Date d'ARRIVEE du reply (Rudy 16/11) : `at` est l'heure
                            # de TRAITEMENT. Confondre les deux cachait qu'une reponse du
                            # 2 novembre n'etait remontee que le 16.
                            "reply_at": (reply.created_at.isoformat() if reply.created_at else None),
                            "from": reply.from_email,
                            "subject": reply.subject,
                            "intent": "orphan_no_prospect",
                            "status": "silencieux (pas de prospect MR)",
                            "reply": _trim_quoted_history(_strip_html(reply.body))[:300],
                            "response": "",
                        })
                    if not dry_run:
                        _mark_done(reply.message_id)
                    processed_count += 1
                    return

                previous_sent_text = ""
                fil_illisible = False
                if prospect is not None:
                    try:
                        thread = mr.get_prospect_thread(prospect.prospect_id)
                        sent_msgs = [m for m in thread if m.type in ("Sent", "SentManual")]
                        if sent_msgs:
                            original_outreach = sent_msgs[0]
                            # Le DERNIER message qu'on a envoyé avant ce reply
                            # (peut contenir les créneaux proposés → résolution "ok mardi").
                            prior = [m for m in sent_msgs if m.created_at <= reply.created_at]
                            last_sent = (prior or sent_msgs)[-1]
                            previous_sent_text = _trim_quoted_history(_strip_html(last_sent.body), 1500)
                    except Exception as e:
                        # FIL ILLISIBLE != FIL VIDE (même leçon que le 12-13/11).
                        # Sans le fil, tous les garde-fous sont aveugles : « Rudy a
                        # déjà répondu », clôture déjà envoyée, plafond d'envois.
                        # Une alerte peut remonter, mais aucune réponse ne part
                        # (voir le test de fil_illisible avant la rédaction).
                        fil_illisible = True
                        print(f"  !! get_prospect_thread failed: {e}")

                # === ROUTAGE MULTI-CLIENTS ===
                # Rattache ce reply au bon client, ancré sur la MAILBOX d'envoi
                # (from_email du 1er Sent du thread), puis la campagne, puis (2+
                # clients, aucun signal connu) un fallback LLM qui lit le cold mail.
                # Pas sûr → needs_triage : l'alerte partira "à trier" (Rudy tranche
                # dans le dashboard, et le système apprend). Vide clients_list =
                # mono-client → active_client None → comportement legacy inchangé.
                active_client = None
                client_needs_triage = False
                if space_id:
                    # Un workspace = un client, par construction : pas de routage
                    # ni de triage, l'appartenance ne fait aucun doute.
                    active_client = next(
                        (c for c in clients_list if c.get("id") == space_id), None
                    )
                elif clients_list:
                    _sender_mb = original_outreach.from_email if original_outreach else None
                    _route = _clients.route(clients_list, _sender_mb, reply.campaign_id)
                    active_client = _route["client"]
                    client_needs_triage = _route["needs_triage"]
                    if client_needs_triage and original_outreach:
                        try:
                            _orig_txt = _trim_quoted_history(_strip_html(original_outreach.body), 2000)
                            _cid, _conf = _clients.infer_client_llm(
                                drafter.client, clients_list, _orig_txt
                            )
                            if _cid:
                                _match = next((c for c in clients_list if c.get("id") == _cid), None)
                                if _match:
                                    active_client = _match
                                    client_needs_triage = False
                                    # APPREND : mémorise mailbox/campagne pour ce client.
                                    if kvstore and kvstore.kv_available():
                                        try:
                                            _upd = _clients.learn(_match, _sender_mb, reply.campaign_id)
                                            clients_list = [
                                                _upd if c.get("id") == _cid else c
                                                for c in clients_list
                                            ]
                                            kvstore.set_clients(clients_list)
                                            active_client = _upd
                                        except Exception:  # noqa: BLE001
                                            pass
                        except Exception:  # noqa: BLE001
                            pass

                # CAP ANTI-PING-PONG : si le bot a déjà répondu N fois sur ce thread,
                # on ne veut plus AUTO-RÉPONDRE (évite le ping-pong type pharmacie-
                # bonnatrait : 7 "mauvaise personne" → 7 réponses inutiles). MAIS on
                # ne coupe PAS ici : on pose juste un flag. Le silence ne s'appliquera
                # qu'aux intents AUTO-ENVOI après classification — un lead chaud /
                # RDV / demande d'info doit TOUJOURS être remonté en ALERTE, même
                # au-delà du cap (cas stephanie@bryceparis : 2 échanges puis "appelez-
                # moi au 06…" → alerte, jamais silence).
                # Compte les Sent/SentManual (dédup par msgId) qui suivent un Reply.
                PROSPECT_REPLY_CAP = int(os.environ.get("PROSPECT_REPLY_CAP", "2"))
                _cap_reached = False
                if (
                    (not args.only_email or args.rattrapage)
                    and not args.reprocess
                    and thread
                    and len(thread) >= 3  # au moins 1 cold + 1 reply + 1 réponse bot
                ):
                    ordered = sorted(thread, key=lambda m: m.created_at)
                    bot_msg_ids: set[str] = set()
                    seen_first_reply = False
                    for _m in ordered:
                        if _m.created_at >= reply.created_at:
                            break
                        if _m.type == "Reply":
                            seen_first_reply = True
                        elif _m.type in ("Sent", "SentManual") and seen_first_reply:
                            bot_msg_ids.add(_m.message_id)
                    _cap_reached = len(bot_msg_ids) >= PROSPECT_REPLY_CAP
                    if _cap_reached:
                        print(f"  >> CAP atteint ({len(bot_msg_ids)} réponses sur ce thread) — pas d'auto-envoi, mais on classifie (les alertes passent quand même)")

                # IDEMPOTENCE : si une réponse (Sent/SentManual) existe déjà APRÈS ce
                # reply, c'est que le thread a déjà été traité — par le bot OU par Rudy
                # à la main. On ne retraite pas (zéro doublon + respect du travail manuel).
                # SEUL --reprocess bypasse (debug). --only-email respecte désormais
                # l'idempotence → le bouton "Pour cet email" ne double-envoie plus,
                # mais retry si l'envoi précédent avait échoué (pas de Sent dans le thread).
                if not args.reprocess and thread:
                    already_handled = any(
                        m.type in ("Sent", "SentManual") and m.created_at > reply.created_at
                        for m in thread
                    )
                    if already_handled:
                        print("  >> DÉJÀ TRAITÉ (réponse postérieure déjà dans le thread) — skip")
                        log_entry["intent"] = "already_handled"
                        log_entry["actions"] = ["skip (déjà répondu dans le thread)"]
                        logf.write(json.dumps(log_entry, ensure_ascii=False) + "\n")
                        # Marqueur KV → on ne refera plus le get_thread coûteux pour
                        # ce reply (cas répondu manuellement par Rudy notamment).
                        _mark_done(reply.message_id)
                        skipped_count += 1
                        return

                # RÉCUPÉRATION CORPS COMPLET si la preview est vide/illisible.
                # L'API ManyReach tronque le corps (preview) → parfois vide alors
                # que le vrai message existe (cas Visoanska 10/08). On refetch en
                # fullBodies pour VRAIMENT lire le message avant de classifier.
                _clean_check = _trim_quoted_history(_strip_html(reply.body)).strip()
                if len(_clean_check) < 6:
                    try:
                        _full = mr.fetch_full_body(reply.from_email, reply.subject, reply.message_id)
                        if _full and len(_trim_quoted_history(_strip_html(_full)).strip()) > 5:
                            reply = _dc_replace(reply, body=_full)
                            _clean_check = _trim_quoted_history(_strip_html(reply.body)).strip()
                            print("  >> Corps vide en preview → récupéré via fullBodies")
                            # Re-check bounce/auto sur le corps RÉCUPÉRÉ : si la
                            # preview était vide, le pré-filtre bounce n'avait rien
                            # vu → un auto-reply (OOO) aurait fini en alerte. On le
                            # silence maintenant (cas joliebibi "Auto Reply" OOO).
                            if is_bounce_or_auto(reply):
                                print("  >> Auto-reply/OOO détecté après récupération — silencieux")
                                log_entry["intent"] = "bounce_or_auto"
                                log_entry["actions"] = ["skip (auto-reply après fullBodies)"]
                                logf.write(json.dumps(log_entry, ensure_ascii=False) + "\n")
                                if not dry_run:
                                    _mark_done(reply.message_id)
                                processed_count += 1
                                return
                    except Exception as _e:  # noqa: BLE001
                        print(f"  !! fetch_full_body: {_e}")

                # PAS DE SILENCE pour une demande RGPD (Rudy 15/12 : délai légal
                # d'un mois), relue ici sur le corps complet ; ni pour un STOP
                # mêlé à un changement d'adresse sans autre adresse : il doit être
                # appliqué (revue du 22/12, voir _arret_sans_relais).
                _legal = _legal or is_legal_request(_clean_check, reply.subject or "")
                _arret = _arret_sans_relais(_clean_check, reply.from_email, reply.subject or "")

                # MESSAGE VIDE / ILLISIBLE (contenu non exposé par l'API, ex.
                # certains emails iPhone — cas metaphase 10/08) : on ne DEVINE PAS.
                # C'est un vrai reply d'un prospect non-terminal → ALERTE forcée
                # (Rudy lit le message dans ManyReach). Placeholder non vide pour
                # ne pas être masqué par le filtre "pas de contenu" du dashboard.
                # RÉPONSE PAR CHIFFRE (« Répondez 1, 2 ou 3 ») — sans IA, et AVANT
                # le filet "message vide" : un simple « 1 » fait 1 caractère, il
                # partait donc en alerte « illisible » au lieu d'être traité.
                # Rudy 29/09 : « 1 » = pas intéressé → il reçoit quand même la
                # réponse type (avant : unsubscribe = silence + blacklist).
                # CHANGEMENT D'ADRESSE / DÉPART (Rudy 11/11). « L'adresse mail de
                # l'A.L.I a changé, écrivez désormais à … », « Photo WilliamB a
                # changé de propriétaire, notre nouvelle adresse est … ». Ces
                # réponses n'appellent ni alerte ni réponse : elles encombraient
                # le dashboard, et Rudy les marquait « Unsub » pour s'en
                # débarrasser — ce qui bloquait ensuite Lead Finder, pour qui un
                # Unsub ne se contourne jamais. La nouvelle adresse était perdue.
                # On se tait donc ici, SANS toucher au statut du prospect : c'est
                # Lead Finder qui réinscrit la nouvelle adresse dans la même
                # campagne (deux passages par jour) puis désinscrit l'ancienne.
                #
                # RÉPONDEUR DÉTECTÉ PAR LE DÉLAI (Rudy 11/11). Quatre rattrapages
                # de formulation dans la journée : « ceci est un message
                # automatique », puis « ce message EST une réponse automatique »,
                # puis un répondeur qui ne se déclare pas du tout (Margaux
                # Terrou). Courir après le vocabulaire est perdu d'avance.
                # Le DÉLAI, lui, ne ment pas : personne n'écrit 400 caractères
                # dans les cinq minutes qui suivent un email qu'il n'attendait
                # pas. Les deux conditions ensemble (long ET immédiat) ne laissent
                # passer aucune vraie réponse : un humain qui répond vite répond
                # court (« oui », « non merci », « rappelez-moi »).
                _silence = None
                _new_addr = _nouvelle_adresse_annoncee(
                    _clean_check, reply.from_email)
                if _legal:
                    pass
                elif _ADDRESS_CHANGE_RE.search(_clean_check) and not _arret:
                    _silence = "changement d'adresse / départ"
                elif _new_addr:
                    _silence = f"nouvelle adresse annoncée ({_new_addr})"
                elif _reponse_instantanee(thread, reply) is not None:
                    _silence = (f"répondeur automatique (réponse "
                                f"{int(_reponse_instantanee(thread, reply))} s après notre envoi)")
                else:
                    try:
                        _prev_sent = [m for m in (thread or [])
                                      if m.type in ("Sent", "SentManual")
                                      and m.created_at <= reply.created_at]
                        if _prev_sent and len(_clean_check) >= _AUTO_MIN_CHARS:
                            _delai = (reply.created_at - max(
                                m.created_at for m in _prev_sent)).total_seconds()
                            if 0 <= _delai <= _AUTO_MAX_DELAY_S:
                                _silence = (f"répondeur automatique "
                                            f"({int(_delai)} s après notre envoi, "
                                            f"{len(_clean_check)} caractères)")
                    except Exception:  # noqa: BLE001
                        pass
                if _silence:
                    print(f"  >> SILENCIEUX — {_silence}")
                    log_entry["intent"] = "bounce_or_auto"
                    log_entry["actions"] = [f"silent ({_silence})"]
                    logf.write(json.dumps(log_entry, ensure_ascii=False) + "\n")
                    if kvstore and kvstore.kv_available():
                        kvstore.log_action({
                            "at": now_utc.isoformat(),
                            # Date d'ARRIVEE du reply (Rudy 16/11) : `at` est l'heure
                            # de TRAITEMENT. Confondre les deux cachait qu'une reponse du
                            # 2 novembre n'etait remontee que le 16.
                            "reply_at": (reply.created_at.isoformat() if reply.created_at else None),
                            "from": reply.from_email,
                            "subject": reply.subject,
                            "intent": "bounce_or_auto",
                            "status": f"silencieux ({_silence})",
                            "reply": _clean_check[:500],
                            "response": "(aucune réponse, aucune alerte)",
                            "prospect_email": (prospect.email if prospect else None),
                            "client_id": (active_client or {}).get("id") or space_id,
                        })
                    if not dry_run:
                        _mark_done(reply.message_id)
                    skipped_count += 1
                    return

                _digit_choice = None
                _dm = _DIGIT_CHOICE_RE.match(_clean_check)
                if _dm and original_outreach and _OPTIONS_CONVENTION_RE.search(
                    _strip_html(original_outreach.body or "")
                ):
                    _digit_choice = {
                        "1": "not_interested_polite",   # réponse type envoyée
                        "2": "objection_timing",        # alerte (recontact)
                        "3": "interested_warm",         # alerte (lead chaud)
                    }[_dm.group(1)]

                _empty_body = len(_clean_check) < 6 and not _digit_choice
                if _digit_choice:
                    print(f"  >> Réponse « {_dm.group(1)} » (convention 1/2/3) → {_digit_choice}")
                    classification = quick_classification(_digit_choice, _clean_check)
                elif _empty_body:
                    print("  >> Message vide/illisible via l'API → ALERTE (Rudy lit dans ManyReach)")
                    from src.classifier import Classification as _ClsEmpty
                    classification = _ClsEmpty(
                        intent="ask_more_info", confidence=0.5,
                        key_phrase="(message reçu mais illisible via l'API)",
                        redirected_email=None, redirected_to=None, language="fr",
                        reasoning="corps vide/non récupérable → alerte, jamais de réponse auto",
                    )
                else:
                    # PRÉ-TRI SANS IA (économie tokens) : STOP / « non merci » net et
                    # court → intent posé par règle. Le moindre doute (date/heure,
                    # question, nuance, redirection…) → classifier IA comme avant.
                    # Les garde-fous ci-dessous s'appliquent de la même façon.
                    _quick = None
                    if not _DATETIME_RE.search(_clean_check):
                        _quick = quick_intent(_clean_check, reply.subject)
                    if _quick:
                        print(f"  >> PRÉ-TRI sans IA : {_quick}")
                        classification = quick_classification(_quick, _clean_check)
                    else:
                        classification = classifier.classify(
                            reply,
                            original_outreach=original_outreach,
                            previous_message=previous_sent_text,
                        )
                print(
                    f"  CLASSIFIED  intent={classification.intent}  "
                    f"conf={classification.confidence:.2f}  "
                    f"lang={classification.language}"
                )

                # GARDE-FOU POST-CLASSIFIER : acquiescement court → interested_warm.
                # Cas vu sur jean@seiche-impression.fr : Claude avait classé "OUI
                # Merci, Jean." en AUTOSEND → bot a envoyé une réponse neutre à
                # un lead chaud qui avait dit OUI pour recevoir la plaquette.
                # Heuristique : si reply court (< 150 chars hors signature) ET
                # commence par un acquiescement explicite, on force interested_warm
                # (= alerte Rudy, pas de réponse auto qui pourrait être maladroite).
                _clean_body = _trim_quoted_history(_strip_html(reply.body)).strip()

                # STOP / DÉSINSCRIPTION → unsubscribe GARANTI (déterministe, RGPD).
                # Rudy (31/07) : "si quelqu'un répond stop, mets-le en blacklist
                # ManyReach / unsubscribed". On ne dépend pas de l'IA : dès qu'un
                # signal d'arrêt clair est détecté, on FORCE unsubscribe → la
                # branche ALWAYS_SILENT exécute blacklist_emails + statut Unsub.
                if is_stop_signal(_clean_body, reply.subject) and classification.intent != "unsubscribe":
                    print(f"  >> STOP/désinscription détecté — force unsubscribe (blacklist + Unsub) [était {classification.intent}]")
                    classification = _dc_replace(
                        classification,
                        intent="unsubscribe",
                        confidence=max(classification.confidence, 0.97),
                    )

                # DEMANDE RGPD / JURIDIQUE → legal_request, PRIORITAIRE sur tout
                # (stop, refus, intérêt) : blacklist + Unsub + ALERTE, jamais de
                # réponse automatique (Rudy 15/12/2026).
                if is_legal_request(_clean_body, reply.subject) and classification.intent != "legal_request":
                    print(f"  ⚖️ RGPD / juridique — force legal_request (blacklist + alerte) [était {classification.intent}]")
                    classification = _dc_replace(
                        classification,
                        intent="legal_request",
                        confidence=max(classification.confidence, 0.99),
                    )

                # On enlève les signatures basiques pour évaluer la longueur réelle
                _body_first_line = _clean_body.split("\n")[0].strip()
                _body_short = _clean_body[:200].lower()
                _body_full_low = _clean_body.lower()
                _affirmatives = (
                    "oui", "yes", "ok", "okay", "d'accord", "daccord",
                    "volontiers", "avec plaisir", "bien sûr", "bien sur",
                    "carrément", "carrement", "absolument",
                )
                _starts_affirmative = any(
                    _body_short.lstrip(" \t.!?-•*>\"'").startswith(a)
                    or _body_first_line.lower().strip(" .!?-:") == a
                    for a in _affirmatives
                )
                if (
                    _starts_affirmative
                    and len(_clean_body) < 250
                    and classification.intent not in ("interested_warm", "meeting_confirmed", "ask_more_info")
                ):
                    print(f"  ⚠️ Override classifier ({classification.intent} → interested_warm) : reply court avec acquiescement explicite")
                    # Classification est un dataclass FROZEN → pas de mutation in-place
                    # ('cannot assign to field intent'). On recrée l'instance.
                    classification = _dc_replace(
                        classification,
                        intent="interested_warm",
                        confidence=max(classification.confidence, 0.85),
                    )

                # GARDE-FOU ÉLARGI (2026-06-15) — BIAIS VERS L'ALERTE.
                # Le coût d'une fausse alerte (Rudy relit un truc auto-gérable) est
                # FAIBLE. Le coût d'un faux auto-send (le bot répond maladroitement
                # à une opportunité chaude) est ÉLEVÉ et silencieux. Donc dès qu'un
                # reply contient un signal clair d'intérêt / RDV / demande d'info /
                # "plus tard", on FORCE l'intent ALERT_ONLY correspondant, même si
                # le classifier avait dit AUTOSEND. Cas vus le 15/06 : biorniz
                # ("j'aimerais des précisions"), atelier.bosc ("on peut s'appeler,
                # vos dispos ?"), stephanie ("recontactez-moi dans 6 mois") →
                # auto-répondus au lieu d'alertés.
                _meeting_signals = (
                    "quelles sont vos disponibilit", "vos disponibilit",
                    "de la disponibilit", "des disponibilit", "j'ai de la dispo",
                    "on peut s'appeler", "on peut se voir", "on peut échanger",
                    "on peut se parler", "peut-on s'appeler", "peut on s'appeler",
                    "rappelez-moi", "rappelez moi", "me rappeler", "un créneau",
                    "un creneau", "caler un", "fixer un rendez", "prendre rendez",
                    "un rdv", "passer un appel", "un call", "par téléphone",
                    "par telephone", "mon numéro", "mon numero", "joignable au",
                    "disponible lundi", "disponible mardi", "disponible mercredi",
                    "disponible jeudi", "disponible vendredi", "lundi matin",
                    "quand êtes-vous", "quand seriez-vous",
                )
                _info_signals = (
                    "j'aimerais des précisions", "j'aimerais des precisions",
                    "des précisions", "des precisions", "pouvez-vous m'en dire",
                    "pouvez vous m'en dire", "en savoir plus", "plus d'informations",
                    "plus d'infos", "plus de détails", "plus de details",
                    "envoyez-moi", "envoyez moi", "votre plaquette", "une plaquette",
                    "vos tarifs", "votre tarif", "combien", "votre offre",
                    # Parler de NOS honoraires, c'est se projeter dans la
                    # prestation (Rudy 06/11). « budget » et « trésorerie » sont
                    # volontairement ABSENTS : « je n'ai pas le budget » est le
                    # refus de prix plat, que Rudy veut auto-répondu (11/08).
                    "vos honoraires", "vos prestations", "votre devis",
                    "comment ça marche", "comment ca marche", "c'est quoi",
                    "c'est payant", "vous faites quoi", "de quoi s'agit",
                    "qui êtes-vous", "vous êtes qui", "j'ai reçu votre mail",
                )
                _contact_signals = (
                    "pourriez-vous me contacter", "pouvez-vous me contacter",
                    "me contacter", "qu'on discute", "qu'on échange", "qu'on en discute",
                    "on discute", "on en discute", "je veux bien", "ça m'intéresserait",
                )
                # Marqueurs de REFUS net : si présents, on NE force PAS ask_more_info
                # sur un simple "?" (une question rhétorique dans un refus reste refus).
                _refusal_markers = (
                    "pas intéress", "pas interess", "intéresse pas", "interesse pas",
                    "non merci", "aucun besoin",
                    "pas besoin", "pas de besoin", "rien besoin", "n'ai pas besoin",
                    "n'avons pas besoin", "déjà équipé", "deja equipe",
                    "pas concerné", "pas concerne", "ne souhaite pas", "pas un sujet",
                )
                # ⚠️ NE garder QUE les vraies demandes de recontact EXPLICITES.
                # Les soft-no ("plus tard", "pas pour le moment", "pas pour
                # l'instant", "ce n'est pas le moment") sont désormais des refus
                # polis → not_interested_polite (réponse auto), PAS des alertes
                # (feedback Rudy 16/06 : n.david, gpharmaciese, anne.dumas).
                _timing_signals = (
                    "recontactez-moi", "recontactez moi", "recontactez-nous",
                    "recontactez nous", "recontacter", "revenez vers moi",
                    "revenir vers moi", "rappelez-moi en", "rappelez-moi dans",
                    "recontactez-moi en", "recontactez-moi dans",
                    "représentez-moi", "representez-moi", "à la rentrée",
                )
                _interest_signals = (
                    "ça m'intéresse", "ca m'intéresse", "cela m'intéresse",
                    "ça nous intéresse", "ca nous interesse", "je suis intéressé",
                    "nous sommes intéressé", "ce qui m'intéresse",
                    # BESOIN EXPRIMÉ (Rudy 06/11, cas dita.madrid). Elle écrit
                    # « qui tombe à pic, car je suis à la recherche d'une personne
                    # avec vos compétences », liste deux chantiers précis, et sa
                    # SEULE réserve est la trésorerie. Aucun marqueur ne la
                    # reconnaissait : le classifieur a vu une objection de prix —
                    # auto-répondue depuis le 11/08 — et lui a envoyé la clôture
                    # polie « je ne vous dérange pas plus ». Un prospect qui
                    # exprime un besoin n'est JAMAIS une clôture.
                    "à la recherche", "a la recherche", "tombe à pic", "tombe a pic",
                    "je cherche", "nous cherchons", "je recherche", "nous recherchons",
                    "j'ai besoin", "nous avons besoin", "on a besoin",
                    "vos compétences", "vos competences",
                    "future collaboration", "collaborer avec vous",
                    "travailler avec vous", "une collaboration",
                    "votre aide", "m'accompagner", "nous accompagner",
                )
                _has_refusal = any(r in _body_full_low for r in _refusal_markers)
                # LE PROSPECT RÉPOND AUX QUESTIONS DE QUALIFICATION (Rudy 24/09,
                # cas école Grande Bastide Cazaulx) : il décrit ses locaux (« 13
                # classes et l'espace administratif », SIRET, étage unique…). Même
                # s'il ajoute une réserve (« votre dotation ne couvre pas tout »),
                # c'est un prospect ENGAGÉ, jamais un refus : le bot avait envoyé
                # une clôture polie (« déjà équipé ») à une école intéressée.
                _has_details = bool(_DETAILS_RE.search(_clean_body))
                # UN CONTACT DONNÉ (email d'un autre service/personne) : c'est une
                # piste exploitable, elle doit remonter — pas juste recevoir la
                # réponse type « mauvais interlocuteur » (cas EVS Chantemerle).
                _our_mailbox = (reply.to_email or "").lower()
                _our_domain = _our_mailbox.split("@")[-1] if "@" in _our_mailbox else ""
                _has_contact_lead = any(
                    _e.lower() != (reply.from_email or "").lower()
                    and _e.lower() != _our_mailbox
                    and not (_our_domain and _e.lower().endswith("@" + _our_domain))
                    for _e in _OTHER_EMAIL_RE.findall(_clean_body)
                )
                # HEURE/DATE dans la réponse du prospect = signal RDV FORT → alerte
                # (Rudy 18/08 : ne jamais auto-répondre à un prospect qui propose/
                # accepte un créneau). Évalué sur le corps NETTOYÉ (pas la citation).
                _has_datetime = bool(_DATETIME_RE.search(_clean_body))
                _forced = None
                if _has_details or _has_contact_lead:
                    # Détails de locaux OU contact transmis → ALERTE, quoi qu'ait
                    # dit le classifier (y compris « déjà équipé » / « pas nous »).
                    _forced = "ask_more_info"
                elif _has_datetime or any(s in _body_full_low for s in _meeting_signals):
                    _forced = "meeting_confirmed"
                elif any(s in _body_full_low for s in _interest_signals) or \
                        any(s in _body_full_low for s in _contact_signals):
                    _forced = "interested_warm"
                elif any(s in _body_full_low for s in _info_signals):
                    _forced = "ask_more_info"
                elif any(s in _body_full_low for s in _timing_signals):
                    _forced = "objection_timing"
                # FILET : une QUESTION courte non-refus ("Localnord ?", "c'est
                # quoi ?", "vous êtes qui ?") = demande d'info → ALERTE. Évite
                # qu'un point d'interrogation isolé finisse en silence/refus.
                elif ("?" in _clean_body and len(_clean_body) < 220 and not _has_refusal):
                    _forced = "ask_more_info"
                # On force l'ALERTE si le classifier avait choisi une voie qui NE
                # remonte PAS à Rudy : auto-envoi (refus/objection) OU silence
                # "mauvaise personne". Le coût d'une fausse alerte est faible ; le
                # coût d'un lead auto-clôturé/silencié est ÉNORME (feedback Rudy
                # 08/08 : willy, pascal, anne, lv-drone auto-clôturés à tort).
                _overridable = (
                    classification.intent in AUTOSEND_ELIGIBLE
                    or classification.intent == "wrong_person_redirect"
                )
                if _forced and _overridable and (not _has_refusal or _has_details or _has_contact_lead):
                    print(f"  ⚠️ Override classifier ({classification.intent} → {_forced}) : signal d'opportunité détecté → ALERTE (biais sécurité)")
                    # dataclass FROZEN → recrée l'instance (pas de mutation in-place)
                    classification = _dc_replace(
                        classification,
                        intent=_forced,
                        confidence=max(classification.confidence, 0.80),
                    )

                # GARDE-FOU ANTI-DEVINETTE (feedback Rudy 10/08) : on N'AUTO-RÉPOND
                # (not_interested_polite = seul intent auto-envoi) QUE si le message
                # est un REFUS CLAIR (non / pas intéressé / pas de besoin / stop /
                # bonne continuation…). Si le bot a mis "pas intéressé" SANS refus
                # net (message vide, ambigu, pas compris) → il DEVINE → on bascule
                # en ALERTE (ask_more_info) pour que Rudy tranche, plutôt qu'une
                # réponse auto au pif (cas Visoanska : msg "vide" → réponse bidon).
                if classification.intent in _AUTOSEND_NEEDS_CLEAR_NO and not _digit_choice:
                    _cl = _clean_body.lower()
                    _has_marker = (any(m in _cl for m in _CLEAR_NO_MARKERS)
                                   or any(m in _cl for m in _FLAT_REFUSAL_MARKERS)
                                   or bool(_REFUS_FORME_RE.search(_cl)))
                    # ROBUSTESSE (feedback Rudy 13/08 : "Cela nous interesse pas").
                    # Les refus se formulent de 1000 façons (ordre des mots, sans
                    # "ne", fautes/accents) : plutôt que de courir après chaque
                    # variante dans la whitelist, si le classifier est CONFIANT sur
                    # un message COURT contenant une négation nette (pas/non/aucun…),
                    # on fait confiance = réponse auto. Les signaux d'opportunité
                    # (question, RDV, demande d'info) ont déjà été captés plus haut
                    # → s'il y en avait, l'intent ne serait plus not_interested_polite.
                    # CONFIANCE GRADUÉE (Rudy 14/11). Exiger un mot de négation
                    # renvoyait en ALERTE des refus qui n'en contiennent aucun :
                    # « je suis déjà accompagnée pour mon site » (Linda Kortylak),
                    # « ma fille gère mes media » (Yannick Guerton). Pire, ils
                    # ressortaient étiquetés « demande d'infos » — un faux
                    # libellé en plus d'une fausse alerte. Au-dessus de 0,90 sur
                    # un message court, on fait confiance au classifieur sans
                    # chercher de négation ; entre 0,85 et 0,90 on en exige une.
                    _short_confident_no = (
                        len(_clean_body) < 250
                        and (
                            classification.confidence >= 0.90
                            or (classification.confidence >= 0.85
                                and re.search(r"\b(pas|non|aucun|rien|jamais)\b", _cl))
                        )
                    )
                    # « NON » SEC (Rudy 22/10, antoine@victorie-music.com) : le
                    # message fait 3 caractères, le seuil en exigeait 4 — un refus
                    # on ne peut plus net repartait donc en ALERTE, et le bot
                    # l'avait même étiqueté « demande d'infos ». Rudy : « quand
                    # vraiment le mec dit non, ne me fais pas remonter l'alerte ».
                    _clear_no = _is_bare_no(_cl) or (
                        len(_clean_body) >= 4 and (_has_marker or _short_confident_no))
                    if not _clear_no:
                        print(f"  ⚠️ {classification.intent} SANS refus explicite "
                              f"→ ALERTE (pas de réponse auto au pif)")
                        classification = _dc_replace(
                            classification, intent="ask_more_info",
                            confidence=max(classification.confidence, 0.6),
                        )

                # « JE TRANSMETS AU BON INTERLOCUTEUR » (Rudy 01/10, cas neo-tel) :
                # ce n'est NI un refus NI un « ce n'est pas nous » — le message
                # part au décideur. Le bot envoyait la clôture polie (« auriez-vous
                # en tête un ou des contacts ? ») à quelqu'un qui venait de dire
                # qu'il faisait suivre. Désormais : ALERTE SEULE, aucune réponse
                # auto, et le prospect reste actif (statut Neutral, pas de refus).
                if (
                    _FORWARDING_RE.search(_clean_body)
                    and classification.intent not in ALERT_ONLY
                    and classification.intent not in ("unsubscribe", "hostile")
                ):
                    print(f"  ⚠️ « Je transmets » : {classification.intent} → ALERTE (pas de réponse auto)")
                    classification = _dc_replace(
                        classification, intent="interested_lukewarm",
                        confidence=max(classification.confidence, 0.8),
                    )

                # FIL DÉJÀ CLÔTURÉ (Rudy 13/10, cas Coshéa Intérieurs). Elle
                # refuse poliment → le modèle de clôture part, c'est correct. Elle
                # répond gentiment À LA QUESTION du modèle (« les personnes que je
                # connais ont déjà quelqu'un ») → le bot lui renvoie LE MÊME
                # MODÈLE 18 min plus tard, puis un 3e message, et la classe
                # « mauvaise personne » parce qu'elle cite des noms. Trois envois
                # automatiques en 48 min. Le cap anti-ping-pong (2) ne mordait
                # qu'au 3e.
                # Une fois le modèle de clôture parti, le fil est TERMINÉ : plus
                # d'envoi, plus d'alerte. Seule une marque d'intérêt explicite du
                # prospect (porte ouverte) peut le rouvrir — et en ALERTE.
                _reply_txt_clean = _trim_quoted_history(_strip_html(reply.body))[:1200]
                _closed = _closure_already_sent(thread, reply.created_at)
                # Le modèle se termine par « voudriez-vous voir ce que cela
                # pourrait donner ? » (Rudy 16/10). Un « oui, volontiers » à CETTE
                # question est une PISTE : on rouvre, mais en ALERTE — jamais en
                # renvoyant un modèle (règle du 13/10 : alerte ⇒ pas d'envoi).
                _reopen = bool(
                    _closed
                    and _OPEN_DOOR_RE.search(_reply_txt_clean or "")
                    and classification.intent not in
                    ("unsubscribe", "hostile", "bounce_or_auto")
                )
                if _reopen and classification.intent not in ALERT_ONLY:
                    print(f"  ↗ Fil clôturé mais le prospect rouvre "
                          f"({classification.intent}) → ALERTE")
                    classification = _dc_replace(
                        classification, intent="ask_more_info",
                        confidence=max(classification.confidence, 0.8),
                    )
                if _closed and not _reopen and classification.intent != "legal_request":
                    print("  >> MODÈLE DE CLÔTURE DÉJÀ ENVOYÉ — fil terminé, silence")
                    log_entry["intent"] = "closed_thread"
                    log_entry["actions"] = ["silent (modèle de clôture déjà envoyé)"]
                    logf.write(json.dumps(log_entry, ensure_ascii=False) + "\n")
                    if kvstore and kvstore.kv_available():
                        kvstore.log_action({
                            "at": now_utc.isoformat(),
                            # Date d'ARRIVEE du reply (Rudy 16/11) : `at` est l'heure
                            # de TRAITEMENT. Confondre les deux cachait qu'une reponse du
                            # 2 novembre n'etait remontee que le 16.
                            "reply_at": (reply.created_at.isoformat() if reply.created_at else None),
                            "from": reply.from_email,
                            "subject": reply.subject,
                            "intent": "ack_only",
                            "status": "silencieux (fil déjà clôturé — modèle de refus "
                                      "déjà envoyé, le prospect répond par politesse)",
                            "reply": _reply_txt_clean[:500],
                            "response": "(pas de réponse — conversation terminée)",
                            "prospect_email": (prospect.email if prospect else None),
                            "client_id": (active_client or {}).get("id"),
                            "client_name": (active_client or {}).get("name"),
                        })
                    if not dry_run:
                        _mark_done(reply.message_id)
                    skipped_count += 1
                    return

                # PISTE EN COURS (Rudy 16/09, cas école Major) : un prospect déjà
                # remonté en alerte (tag bot de piste) qui réécrit — complément
                # d'info, précision, même « merci » ou « non finalement » — doit
                # TOUJOURS revenir en alerte : c'est une conversation humaine en
                # cours, jamais du silence ni une réponse type. Seuls STOP /
                # hostile restent traités comme tels.
                #
                # MÉMOIRE D'ALERTE (Rudy 13/10, cas bieresicsas) : le tag du
                # prospect peut être en retard d'une passe — la même réponse a été
                # traitée deux fois, une fois en alerte (tag bot:info-requested),
                # une fois en refus poli (modèle envoyé). Rudy : « ils n'auraient
                # pas dû être répondus s'ils sont en alerte ». On double donc le
                # test par une marque écrite en KV AU MOMENT de l'alerte, qui ne
                # peut pas être en retard.
                _already_alerted = False
                if kvstore is not None and kvstore.kv_available():
                    try:
                        _already_alerted = kvstore.was_alerted(
                            reply.from_email, (prospect.email if prospect else ""))
                    except Exception:  # noqa: BLE001
                        _already_alerted = False
                # STATUT POSÉ PAR RUDY (client gagné, rendez-vous calé ou passé) :
                # il pilote ce fil à la main, jamais de réponse type.
                _a_la_main = (suivi_par_rudy(prospect)
                              and classification.intent not in ALWAYS_SILENT)
                if (
                    (is_lead_in_progress(prospect) or _already_alerted or _a_la_main)
                    and classification.intent not in ALERT_ONLY
                    and classification.intent not in ("unsubscribe", "hostile")
                ):
                    _why = ("tag bot" if is_lead_in_progress(prospect) else
                            "alerte déjà levée" if _already_alerted else
                            f"statut {prospect.sending_status} posé par Rudy")
                    print(f"  ⚠️ Piste en cours ({_why}) : {classification.intent} → ALERTE")
                    classification = _dc_replace(
                        classification, intent="ask_more_info",
                        confidence=max(classification.confidence, 0.8),
                    )
                # RÉPONSES AUTO : WEBMARKETING CONSEIL UNIQUEMENT (Rudy 19/10).
                # Un prospect de l'espace Laeris a reçu le modèle de Webmarketing
                # Conseil — growpulser, growposter, refonte de site. Faire la
                # promotion des offres de Rudy depuis l'espace d'un CLIENT est
                # inacceptable : le client parle à SES prospects, pas aux nôtres.
                # Tant qu'un espace n'a pas son propre modèle validé par Rudy, il
                # n'envoie plus rien. Les pistes continuent de remonter en alerte
                # (ALERT_ONLY passe), les bounces restent gérés par leur branche,
                # et les négatifs deviennent simplement silencieux.
                _is_wc = not space_id and not (
                    active_client and not active_client.get("is_default"))
                # ack_only n'est PAS exclu : « merci, bonne journée » reste un
                # humain qui écrit, et Rudy veut voir toutes les touches d'un
                # espace. Seuls bounces, désinscriptions et hostiles se taisent.
                if (not _is_wc
                        and classification.intent not in ALERT_ONLY
                        and classification.intent not in
                        ("unsubscribe", "hostile", "bounce_or_auto")):
                    _space_lbl = space_id or (active_client or {}).get("id") or "?"
                    print(f"  >> ESPACE {_space_lbl} — pas de réponse auto, "
                          f"ALERTE ({classification.intent})")
                    # TOUTES LES TOUCHES REMONTENT (Rudy 19/10). Puisque le bot
                    # n'envoie plus rien dans un espace, le silence ferait perdre
                    # la réponse : personne ne la voit. Un humain a écrit, donc
                    # Rudy (ou son client) doit la voir — y compris un refus
                    # poli, qui reste une information pour le client. Seuls les
                    # bounces, désinscriptions et hostiles restent silencieux :
                    # ils sont écartés plus haut par leur propre branche.
                    _plan_sp = plan_actions(
                        reply=reply, prospect=prospect,
                        classification=classification, draft=None,
                        min_autosend_confidence=min_conf, has_calendar_slots=False,
                    )
                    _plan_sp.actions = [a for a in _plan_sp.actions
                                        if a.kind in ("update_prospect", "add_tag")]
                    if _plan_sp.actions:
                        try:
                            execute_plan(_plan_sp, reply, mr, dry_run=dry_run,
                                         tag_cache=tag_cache)
                        except Exception as _e:  # noqa: BLE001
                            print(f"  !! status update fail: {_e}")
                    log_entry["intent"] = classification.intent
                    log_entry["actions"] = [f"alerte (espace {_space_lbl}, aucun envoi)"]
                    logf.write(json.dumps(log_entry, ensure_ascii=False) + "\n")
                    if kvstore and kvstore.kv_available():
                        _ctx_sp = _alert_context(mr, prospect, thread, reply)
                        _hist_sp = _ctx_sp.pop("history", None)
                        _key_sp = f"{now_utc.isoformat()}|{(reply.from_email or '').lower()}"
                        if _hist_sp:
                            kvstore.set_alert_context(_key_sp, {"history": _hist_sp})
                        kvstore.log_action({
                            "at": now_utc.isoformat(),
                            # Date d'ARRIVEE du reply (Rudy 16/11) : `at` est l'heure
                            # de TRAITEMENT. Confondre les deux cachait qu'une reponse du
                            # 2 novembre n'etait remontee que le 16.
                            "reply_at": (reply.created_at.isoformat() if reply.created_at else None),
                            "from": reply.from_email,
                            "subject": reply.subject,
                            "intent": classification.intent,
                            "status": "🔔 ALERTE — réponse à traiter (aucune réponse "
                                      "auto sur cet espace)",
                            "reply": _trim_quoted_history(_strip_html(reply.body))[:2000],
                            "response": "(le bot n'envoie rien sur cet espace : à toi "
                                        "de répondre ou de transmettre au client)",
                            "prospect_id": (prospect.prospect_id if prospect else None),
                            "campaign_id": reply.campaign_id,
                            "prospect_email": (prospect.email if prospect else None),
                            "message_id": reply.message_id,
                            "sender_mailbox": (original_outreach.from_email
                                               if original_outreach else None),
                            "client_id": (active_client or {}).get("id") or space_id,
                            "client_name": (active_client or {}).get("name"),
                            "prospect_phone": (
                                classification.contact_phone
                                or (prospect.raw.get("phone") if prospect and prospect.raw else None)
                            ),
                            **_ctx_sp,
                            "has_ctx": bool(_hist_sp),
                        })
                        kvstore.mark_alerted(
                            reply.from_email, (prospect.email if prospect else ""))
                    if not dry_run:
                        _mark_done(reply.message_id)
                    processed_count += 1
                    return

                print(f"    key_phrase: {_short(classification.key_phrase, 120)}")
                if classification.redirected_to:
                    print(f"    redirected_to: {classification.redirected_to}")
                if classification.redirected_email:
                    print(f"    redirected_email: {classification.redirected_email}")

                # === RACCOURCI 0 : prospect partage SON calendrier / lien de booking ===
                # Le bot ne peut pas booker dans le calendrier du prospect.
                # → on N'envoie PAS de réponse (sinon on raconte n'importe quoi)
                # → on remonte une ALERTE au dashboard pour que Rudy aille booker
                # → on marque traité (sinon retraitement infini)
                # Une demande d'arrêt passe avant : « STOP » suivi d'une signature
                # Calendly doit désinscrire, pas devenir une alerte.
                if (classification.prospect_offers_calendar
                        and classification.intent not in ("unsubscribe", "hostile")):
                    print("  >> Prospect partage SON calendrier → alerte dashboard, pas de réponse auto")
                    log_entry["intent"] = "interested_warm_calendar_shared"
                    log_entry["confidence"] = classification.confidence
                    log_entry["key_phrase"] = classification.key_phrase
                    log_entry["actions"] = ["alerte envoyée (prospect partage son calendrier)"]
                    log_entry["dry_run"] = dry_run
                    logf.write(json.dumps(log_entry, ensure_ascii=False) + "\n")
                    if kvstore and kvstore.kv_available():
                        kvstore.log_action({
                            "at": now_utc.isoformat(),
                            # Date d'ARRIVEE du reply (Rudy 16/11) : `at` est l'heure
                            # de TRAITEMENT. Confondre les deux cachait qu'une reponse du
                            # 2 novembre n'etait remontee que le 16.
                            "reply_at": (reply.created_at.isoformat() if reply.created_at else None),
                            "from": reply.from_email,
                            "subject": reply.subject,
                            "intent": "interested_warm",
                            "status": "⚠️ ALERTE : prospect partage son calendrier — à booker à la main",
                            "reply": _trim_quoted_history(_strip_html(reply.body))[:2000],
                            "response": "(aucune — Rudy doit aller sur le calendrier du prospect)",
                        })
                        # Verrou alerte / réponse auto, comme les autres alertes.
                        kvstore.mark_alerted(
                            reply.from_email, (prospect.email if prospect else ""))
                    if not dry_run:
                        _mark_done(reply.message_id)
                    processed_count += 1
                    return

                # === RACCOURCI 1 : intents silencieux (unsub / hostile / bounce_or_auto) ===
                # Aucun email à envoyer → on n'a JAMAIS besoin de drafter (économie Sonnet)
                # et la fenêtre d'envoi n'a aucun sens ici. On exécute tout de suite
                # (blacklist + tag) et on marque traité.
                if classification.intent in ALWAYS_SILENT:
                    silent_plan = plan_actions(
                        reply=reply,
                        prospect=prospect,
                        classification=classification,
                        draft=None,
                        min_autosend_confidence=min_conf,
                        has_calendar_slots=False,
                    )
                    silent_results = execute_plan(
                        silent_plan, reply, mr, dry_run=dry_run, tag_cache=tag_cache
                    )
                    for line in silent_results:
                        print(f"    {line}")
                    log_entry["intent"] = classification.intent
                    log_entry["confidence"] = classification.confidence
                    log_entry["key_phrase"] = classification.key_phrase
                    log_entry["actions"] = silent_results
                    log_entry["dry_run"] = dry_run
                    logf.write(json.dumps(log_entry, ensure_ascii=False) + "\n")
                    if kvstore and kvstore.kv_available():
                        kvstore.log_action({
                            "at": now_utc.isoformat(),
                            # Date d'ARRIVEE du reply (Rudy 16/11) : `at` est l'heure
                            # de TRAITEMENT. Confondre les deux cachait qu'une reponse du
                            # 2 novembre n'etait remontee que le 16.
                            "reply_at": (reply.created_at.isoformat() if reply.created_at else None),
                            "from": reply.from_email,
                            "subject": reply.subject,
                            "intent": classification.intent,
                            "status": "exécuté (silencieux)",
                            "reply": _trim_quoted_history(_strip_html(reply.body))[:2000],
                            "response": "(pas de réponse — silencieux)",
                        })
                    if not dry_run:
                        _mark_done(reply.message_id)
                        if kvstore and kvstore.kv_available():
                            kvstore.clear_held_seen(reply.message_id)
                    processed_count += 1
                    return

                # === GARDE DES INTÉRESSÉS (Rudy 14/11) ===
                # Le modèle de REFUS est parti à de vrais intéressés : « Bonjour
                # aujourd'hui 14h45 ? », « avez-vous un N° de téléphone ? », « Oui je
                # veux bien voir », « Qui tombe à pic ». L'IA les avait lus comme des
                # refus. Règle mécanique : un négatif auto-envoyé qui n'a PAS été
                # reconnu sans IA (quick_intent) et dont le texte porte un signe
                # d'ouverture (question, oui, créneau, téléphone, tarif…) ne part
                # pas : il remonte en alerte. Un refus plat reste auto-géré (cas
                # bieresicsas du 13/10 : pas d'alerte pour un refus net).
                if classification.intent in ("not_interested_polite", "objection_price",
                                             "objection_already_have_solution"):
                    _txt_g = _trim_quoted_history(_strip_html(reply.body or ""))[:1200]
                    if (not quick_intent(_txt_g, reply.subject or "")
                            and (_OPEN_DOOR_RE.search(_txt_g) or _OUVERTURE_RE.search(_txt_g))):
                        import dataclasses as _dc
                        print(f"  >> GARDE : « {classification.intent} » mais le texte "
                              f"s'ouvre → alerte, aucun refus envoyé")
                        classification = _dc.replace(classification, intent="interested_lukewarm")

                # === RACCOURCI 1bis : ALERT_ONLY — leads chauds, RDV, plus tard ===
                # Le bot NE répond PAS. Envoie une alerte email à Rudy avec toutes
                # les infos pour qu'il gère manuellement (RDV, lead chaud, "plus
                # tard"). Met juste à jour le statut côté ManyReach + log KV.
                # NOTE : wrong_person_redirect n'est jamais une alerte. Depuis le
                # 15/09 (Rudy), une vraie personne « pas nous » reçoit la réponse
                # type (AUTOSEND) ; les redirections automatiques restent
                # silencieuses (pré-filtre / bounce_or_auto).
                if classification.intent in ALERT_ONLY:
                    print(f"  >> ALERT_ONLY ({classification.intent}) — alerte Rudy, pas de réponse auto")
                    # Le prospect a dit lui-même quand le relancer : on le note.
                    # L'alerte reste (Rudy voit la réponse), mais la date ne se
                    # perd plus dans le fil.
                    _rdv = _date_relance(classification.recontact_datetime, now_utc)
                    if _rdv and not dry_run and kvstore and kvstore.kv_available():
                        try:
                            kvstore.plan_relance(
                                reply.from_email or "", _rdv,
                                classification.key_phrase or "",
                                {
                                    "campaign_id": reply.campaign_id,
                                    "prospect_id": (prospect.prospect_id if prospect else None),
                                    "intent": classification.intent,
                                    "espace": space_id or "",
                                },
                            )
                            print(f"    📅 relance programmée le {_rdv}")
                        except Exception as _e:  # noqa: BLE001
                            print(f"  !! relance non programmée : {_e}")
                    elif _rdv:
                        print(f"    📅 relance qui serait programmée le {_rdv}")
                    # Mise à jour du statut prospect (sans envoyer de mail)
                    alert_plan = plan_actions(
                        reply=reply,
                        prospect=prospect,
                        classification=classification,
                        draft=None,
                        min_autosend_confidence=min_conf,
                        has_calendar_slots=False,
                    )
                    # On exécute uniquement update_prospect + add_tag (pas de send)
                    alert_plan.actions = [a for a in alert_plan.actions
                                          if a.kind in ("update_prospect", "add_tag", "blacklist_email")]
                    if alert_plan.actions:
                        try:
                            execute_plan(alert_plan, reply, mr, dry_run=dry_run, tag_cache=tag_cache)
                        except Exception as _e:  # noqa: BLE001
                            print(f"  !! status update fail: {_e}")
                    # Pas d'envoi automatique — Rudy gère tout depuis le dashboard.
                    # On garde l'enregistrement KV (avec prospect_id pour le lien
                    # ManyReach) + une trace locale.
                    alert_line = f"🔔 ALERTE détectée — visible dashboard ({classification.intent})"
                    print(f"    {alert_line}")
                    # Log KV pour visibilité dans le dashboard
                    log_entry["intent"] = classification.intent
                    log_entry["confidence"] = classification.confidence
                    log_entry["key_phrase"] = classification.key_phrase
                    log_entry["actions"] = [alert_line]
                    log_entry["dry_run"] = dry_run
                    logf.write(json.dumps(log_entry, ensure_ascii=False) + "\n")
                    if kvstore and kvstore.kv_available():
                        # ⚠️ campaign_id = celui DU REPLY (None si orphelin/hors
                        # campagne). C'est lui qui décide du lien dashboard :
                        #   - reply DANS une campagne (classique) → lien ManyReach
                        #     inbox scopé campagne = MARCHE.
                        #   - reply orphelin (campaign_id=None) → la conversation
                        #     n'est dans AUCUNE campagne côté ManyReach, donc une
                        #     URL inbox scopée campagne reste VIDE (confirmé par
                        #     Rudy) → on NE met PAS la campagne d'origine ici (sinon
                        #     lien mort), le dashboard bascule sur mailto.
                        # On garde la campagne d'origine + prospect_email à part,
                        # pour info (badge "conversation hors campagne X").
                        _origin_camp = None
                        if not reply.campaign_id and thread:
                            for _m in sorted(thread, key=lambda x: x.created_at):
                                if _m.type in ("Sent", "SentManual") and _m.campaign_id:
                                    _origin_camp = _m.campaign_id
                                    break
                        # Contexte du transfert : la fiche (légère) reste dans
                        # l'entrée, l'HISTORIQUE part dans sa propre clé — dans
                        # l'entrée il gonflait le journal jusqu'à faire échouer
                        # sa lecture (alertes disparues, 21/09).
                        _ctx = _alert_context(mr, prospect, thread, reply)
                        _ctx_hist = _ctx.pop("history", None)
                        _alert_key = f"{now_utc.isoformat()}|{(reply.from_email or '').lower()}"
                        if _ctx_hist:
                            kvstore.set_alert_context(_alert_key, {"history": _ctx_hist})
                        kvstore.log_action({
                            "at": now_utc.isoformat(),
                            # Date d'ARRIVEE du reply (Rudy 16/11) : `at` est l'heure
                            # de TRAITEMENT. Confondre les deux cachait qu'une reponse du
                            # 2 novembre n'etait remontee que le 16.
                            "reply_at": (reply.created_at.isoformat() if reply.created_at else None),
                            "from": reply.from_email,
                            "subject": reply.subject,
                            "intent": classification.intent,
                            "status": "🔔 ALERTE — à traiter dashboard",
                            "reply": (_trim_quoted_history(_strip_html(reply.body))[:2000]
                                      or "(message reçu mais illisible via l'API "
                                         "- ouvre la conversation pour le lire et répondre)"),
                            "response": alert_line,
                            "prospect_id": (prospect.prospect_id if prospect else None),
                            "campaign_id": reply.campaign_id,   # None si orphelin → mailto
                            "origin_campaign_id": _origin_camp,  # info seulement (badge)
                            "prospect_email": (prospect.email if prospect else None),
                            # message_id du reply → permet de RÉPONDRE via l'API
                            # ManyReach depuis le dashboard (même pour les orphelins
                            # que l'UI ManyReach n'affiche pas). Mailbox d'origine
                            # pour envoyer depuis le bon compte.
                            "message_id": reply.message_id,
                            "sender_mailbox": (original_outreach.from_email if original_outreach else None),
                            # Multi-clients : rattachement + tri manuel + "Mise en
                            # relation". needs_triage=True → badge "à trier" dans le
                            # dashboard (2+ clients, aucun signal connu).
                            "client_id": (active_client or {}).get("id"),
                            "client_name": (active_client or {}).get("name"),
                            "needs_triage": bool(client_needs_triage),
                            "prospect_phone": (
                                classification.contact_phone
                                or (prospect.raw.get("phone") if prospect and prospect.raw else None)
                            ),
                            # Fiche figée à la création de l'alerte (Rudy 16/09) :
                            # le dashboard n'a plus à tout re-récupérer à
                            # l'affichage (il n'y arrivait pas pour toutes les
                            # alertes, ni pour les espaces). L'historique, lui,
                            # est dans sa clé dédiée (cf. _alert_key ci-dessus).
                            **_ctx,
                            "has_ctx": bool(_ctx_hist),
                        })
                        # Verrou : plus aucune réponse auto à ce prospect (13/10).
                        kvstore.mark_alerted(
                            reply.from_email, (prospect.email if prospect else ""))
                    if not dry_run:
                        _mark_done(reply.message_id)
                    processed_count += 1
                    return

                # === SILENCE-CAP ANTI-PING-PONG (post-classification) ===
                # On n'arrive ici QUE pour des intents auto-envoi (ALWAYS_SILENT et
                # ALERT_ONLY ont déjà `continue`). Si le cap est atteint, on se tait
                # au lieu d'auto-répondre une Nème fois — les leads chauds sont déjà
                # partis en alerte plus haut, donc on ne perd jamais un lead.
                if _cap_reached:
                    print(f"  >> CAP atteint + intent auto-envoi ({classification.intent}) — silent (anti ping-pong)")
                    log_entry["intent"] = "ping_pong_cap"
                    log_entry["actions"] = [f"silent (cap {PROSPECT_REPLY_CAP} réponses atteint)"]
                    logf.write(json.dumps(log_entry, ensure_ascii=False) + "\n")
                    if kvstore and kvstore.kv_available():
                        kvstore.log_action({
                            "at": now_utc.isoformat(),
                            # Date d'ARRIVEE du reply (Rudy 16/11) : `at` est l'heure
                            # de TRAITEMENT. Confondre les deux cachait qu'une reponse du
                            # 2 novembre n'etait remontee que le 16.
                            "reply_at": (reply.created_at.isoformat() if reply.created_at else None),
                            "from": reply.from_email,
                            "subject": reply.subject,
                            "intent": "ack_only",
                            "status": f"silencieux (cap {PROSPECT_REPLY_CAP} réponses atteint sur ce thread)",
                            "reply": _trim_quoted_history(_strip_html(reply.body))[:500],
                            "response": "(pas de réponse — anti ping-pong)",
                        })
                    if not dry_run:
                        _mark_done(reply.message_id)
                    skipped_count += 1
                    return

                # === FIL ILLISIBLE : on n'écrit pas à l'aveugle, on reporte ===
                # Non marqué traité : le passage suivant relira le fil.
                if fil_illisible:
                    print("  >> Fil illisible — aucun envoi, reporté au prochain passage")
                    log_entry["intent"] = "deferred_lookup_failed"
                    log_entry["actions"] = ["reporte : fil illisible"]
                    logf.write(json.dumps(log_entry, ensure_ascii=False) + "\n")
                    skipped_count += 1
                    return

                # === RACCOURCI 2 : intent qui enverrait un mail, mais hors fenêtre ===
                # Plutôt que de brûler Sonnet à drafter à chaque run de cron (toutes les
                # 15 min !) pour un message qui ne partira que ce matin, on log UNE FOIS
                # via held_seen (atomic SET NX) et on saute drafter+plan. On garde le
                # reply NON-traité → il sera ré-évalué quand la fenêtre s'ouvrira.
                window_open_now = send_window_open(now_utc) or args.only_email
                if not window_open_now and classification.intent in AUTOSEND_ELIGIBLE:
                    already_held = (
                        kvstore.mark_held_seen(reply.message_id)
                        if (kvstore and kvstore.kv_available())
                        else False
                    )
                    if already_held:
                        print("  >> HORS FENÊTRE — déjà gardé précédemment, on saute (économie tokens)")
                    else:
                        print("  >> HORS FENÊTRE — pas de draft maintenant, gardé pour 9h-19h Paris")
                        if kvstore and kvstore.kv_available():
                            kvstore.log_action({
                                "at": now_utc.isoformat(),
                                # Date d'ARRIVEE du reply (Rudy 16/11) : `at` est l'heure
                                # de TRAITEMENT. Confondre les deux cachait qu'une reponse du
                                # 2 novembre n'etait remontee que le 16.
                                "reply_at": (reply.created_at.isoformat() if reply.created_at else None),
                                "from": reply.from_email,
                                "subject": reply.subject,
                                "intent": classification.intent,
                                "status": "en attente (fenêtre 9h-19h Paris)",
                                "reply": _trim_quoted_history(_strip_html(reply.body))[:2000],
                                "response": "(pas drafté — sera fait à l'ouverture de la fenêtre)",
                            })
                    log_entry["intent"] = classification.intent
                    log_entry["confidence"] = classification.confidence
                    log_entry["actions"] = ["deferred (hors fenêtre)"]
                    logf.write(json.dumps(log_entry, ensure_ascii=False) + "\n")
                    # PAS de append_processed_id → sera réessayé au prochain run
                    processed_count += 1
                    return

                # Draft. (Plus de créneaux Calendar ni de contexte site : les
                # intents qui menaient à une proposition de RDV sont désormais
                # remontés en alerte — Rudy gère les RDV à la main.)
                # RÉPONSE TYPE FIXE (économie tokens) : les 3 négatifs auto ont un
                # texte imposé → envoyé tel quel, sans drafter, quand le compte a
                # un modèle et que le prospect écrit en français. Sinon IA.
                draft = fixed_draft(
                    classification, active_client, space_id=space_id,
                    silent_on_not_interested=silent_on_not_interested,
                    # Rudy 13/11 : refus d'un site → modèle Google Maps,
                    # sinon modèle refonte (choix par campagne puis texte).
                    campaign_id=reply.campaign_id,
                    refus=_trim_quoted_history(_strip_html(reply.body or "")),
                )
                if draft is not None:
                    print(f"  >> {draft.notes}")
                else:
                    draft = drafter.draft(
                        reply=reply,
                        classification=classification,
                        original_outreach=original_outreach,
                        prospect=prospect,
                        style_guide=style_guide,
                        proposed_slots=None,
                        silent_on_not_interested=silent_on_not_interested,
                        company_context="",
                        client_context=(
                            _clients.build_client_draft_context(active_client)
                            if clients_list else ""
                        ),
                    )

                if draft.skip_send:
                    print("  DRAFT  [skip_send=true]  no reply will be sent")
                elif draft.body_html:
                    preview = _short(draft.body_html, 240)
                    print(f"  DRAFT  ({len(draft.body_html)} chars HTML)")
                    print(f"    {preview}")
                if draft.notes:
                    print(f"    notes: {draft.notes}")

                plan = plan_actions(
                    reply=reply,
                    prospect=prospect,
                    classification=classification,
                    draft=draft,
                    min_autosend_confidence=min_conf,
                    has_calendar_slots=False,
                )

                # Controlled test: force-send for the explicitly targeted email
                # Le rattrapage n'est PAS un envoi choisi par Rudy : on garde la
                # décision normale (alerte pour une piste, jamais un brouillon IA
                # envoyé à sa place).
                if args.only_email and not args.rattrapage and draft and draft.body_html and not draft.skip_send:
                    plan.auto_send = True
                    plan.review_reason = ""
                    print("  >>> TEST: envoi forcé pour ce prospect ciblé")

                # SEND WINDOW + CAP : ne pas envoyer hors heures ouvrées, ni au-delà du plafond.
                # Si bloqué ici, on NE marque PAS comme traité → réessai au prochain run.
                send_held = False
                if plan.auto_send and not args.only_email:
                    if not send_window_open(now_utc):
                        plan.auto_send = False
                        send_held = True
                        print("  >> HORS HEURES D'ENVOI — gardé pour le prochain run en horaire ouvré")
                    elif sends_done >= max_sends:
                        plan.auto_send = False
                        send_held = True
                        print(f"  >> PLAFOND {max_sends} envois/run atteint — gardé pour le prochain run")

                if plan.review_reason:
                    print(f"  REVIEW REASON: {plan.review_reason}")

                # Small human-like jitter before a real send (Vercel-safe: a few seconds)
                will_really_send = plan.auto_send and not dry_run and any(
                    a.kind == "send_reply" for a in plan.actions
                )
                if will_really_send:
                    lo, hi = send_cfg.get("inter_send_jitter_seconds", [0, 0])
                    if hi > 0:
                        time.sleep(random.uniform(lo, hi))

                results = execute_plan(plan, reply, mr, dry_run=dry_run, tag_cache=tag_cache)
                for line in results:
                    print(f"    {line}")
                if will_really_send:
                    sends_done += 1

                # NB : meeting_confirmed et objection_timing sont désormais traités
                # en amont par la branche ALERT_ONLY (Rudy gère RDV/relances à la
                # main). Plus de création d'event Google Agenda ici.

                log_entry["reply_clean"] = _trim_quoted_history(_strip_html(reply.body))
                log_entry["original_clean"] = (
                    _trim_quoted_history(_strip_html(original_outreach.body), 1500)
                    if original_outreach
                    else ""
                )
                log_entry["intent"] = classification.intent
                log_entry["confidence"] = classification.confidence
                log_entry["key_phrase"] = classification.key_phrase
                log_entry["redirected_to"] = classification.redirected_to
                log_entry["redirected_email"] = classification.redirected_email
                log_entry["draft_body"] = draft.body_html
                log_entry["draft_notes"] = draft.notes
                log_entry["draft_skip_send"] = draft.skip_send
                log_entry["auto_send"] = plan.auto_send
                log_entry["review_reason"] = plan.review_reason
                log_entry["dry_run"] = dry_run
                log_entry["actions"] = results
                logf.write(json.dumps(log_entry, ensure_ascii=False) + "\n")

                # Journal cloud pour le dashboard (no-op si pas de KV)
                # Valeur par défaut sans KV (passage local) : sinon _sent_ok
                # n'existe pas plus bas → UnboundLocalError.
                _sent_ok = False
                if kvstore and kvstore.kv_available():
                    _resp_txt = ""
                    if draft and draft.body_html:
                        _resp_txt = re.sub(r"<br\s*/?>", "\n", draft.body_html)
                        _resp_txt = re.sub(r"</p>", "\n", _resp_txt)
                        _resp_txt = re.sub(r"<[^>]+>", "", _resp_txt).strip()
                    # ⚠️ VÉRITÉ D'ENVOI (fix 26/08) : le statut se déduit du RÉSULTAT
                    # RÉEL d'execute_plan, PAS de l'intention (plan.auto_send). Avant,
                    # un envoi bloqué par un garde-fou anti-doublon (DÉJÀ RÉPONDU /
                    # DUPLICATE-LOCK) était quand même loggé "envoyé" + macaron
                    # "Répondu" → le dashboard affirmait avoir répondu alors que rien
                    # n'était parti (cas nine.traiteur). On ne ment plus jamais là-dessus.
                    _status, _sent_ok = send_status_from_results(
                        results, send_held=send_held,
                        auto_send=plan.auto_send, dry_run=dry_run,
                    )
                    kvstore.log_action({
                        "at": now_utc.isoformat(),
                        # Date d'ARRIVEE du reply (Rudy 16/11) : `at` est l'heure
                        # de TRAITEMENT. Confondre les deux cachait qu'une reponse du
                        # 2 novembre n'etait remontee que le 16.
                        "reply_at": (reply.created_at.isoformat() if reply.created_at else None),
                        "from": reply.from_email,
                        "subject": reply.subject,
                        "intent": classification.intent,
                        "status": _status,
                        "reply": _trim_quoted_history(_strip_html(reply.body))[:2000],
                        "response": _resp_txt[:1800] if not draft.skip_send else "(pas de réponse — silencieux)",
                        # Pour le dashboard : macaron Répondu/Sans réponse + lien ManyReach.
                        "replied": bool(_sent_ok and not draft.skip_send),
                        "campaign_id": reply.campaign_id,
                        "prospect_email": (prospect.email if prospect else None),
                        "client_id": (active_client or {}).get("id"),
                        "client_name": (active_client or {}).get("name"),
                    })
                    # REDIRECTION = PISTE (Rudy 06/10, cas école des Oliviers :
                    # « les locaux appartiennent à la mairie de Fréjus, c'est
                    # l'interlocuteur à privilégier »). Le prospect nous donne le
                    # VRAI décideur : la réponse polie part (demandé le 15/09),
                    # mais il faut AUSSI une alerte pour aller le contacter.
                    # CONTACT RECOMMANDÉ LISIBLE (Rudy 14/11, cas humy.be) : Lead
                    # Finder l'inscrit lui-même dans la campagne (8 h 15 / 16 h 15),
                    # avec la séquence déjà écrite. Pas d'alerte : il n'y a rien à
                    # faire pour Rudy. Sans adresse lisible, l'alerte reste.
                    from src.recommandation import lire_recommandation as _lire_reco
                    _reco = _lire_reco(reply.body or "", reply.from_email or "")
                    if classification.intent == "wrong_person_redirect" and _reco:
                        print(f"  >> contact recommandé {_reco} → Lead Finder, pas d'alerte")
                    elif classification.intent == "wrong_person_redirect":
                        _ctx_r = _alert_context(mr, prospect, thread, reply)
                        _hist_r = _ctx_r.pop("history", None)
                        _key_r = f"{now_utc.isoformat()}|{(reply.from_email or '').lower()}"
                        if _hist_r:
                            kvstore.set_alert_context(_key_r, {"history": _hist_r})
                        kvstore.log_action({
                            "at": now_utc.isoformat(),
                            # Date d'ARRIVEE du reply (Rudy 16/11) : `at` est l'heure
                            # de TRAITEMENT. Confondre les deux cachait qu'une reponse du
                            # 2 novembre n'etait remontee que le 16.
                            "reply_at": (reply.created_at.isoformat() if reply.created_at else None),
                            "from": reply.from_email,
                            "subject": reply.subject,
                            "intent": "wrong_person_redirect",
                            "status": "🔔 ALERTE — redirection à exploiter",
                            "reply": _trim_quoted_history(_strip_html(reply.body))[:2000],
                            "response": "(réponse type envoyée ; le contact indiqué reste à traiter)",
                            "prospect_id": (prospect.prospect_id if prospect else None),
                            "campaign_id": reply.campaign_id,
                            "prospect_email": (prospect.email if prospect else None),
                            "message_id": reply.message_id,
                            "sender_mailbox": (original_outreach.from_email
                                               if original_outreach else None),
                            "client_id": (active_client or {}).get("id"),
                            "client_name": (active_client or {}).get("name"),
                            "prospect_phone": (
                                classification.contact_phone
                                or (prospect.raw.get("phone") if prospect and prospect.raw else None)
                            ),
                            "redirected_to": classification.redirected_to,
                            "redirected_email": classification.redirected_email,
                            **_ctx_r,
                            "has_ctx": bool(_hist_r),
                        })
                        kvstore.mark_alerted(
                            reply.from_email, (prospect.email if prospect else ""))

                    # « INTERESTED » SELON MANYREACH → TOUJOURS UNE ALERTE
                    # (Rudy 08/10, cas CSEFORMA). Le prospect proposait un
                    # partenariat à la commission : le bot l'a lu comme une
                    # objection PLATE (auto-réponse, demandée le 11/08) et rien
                    # n'est remonté. Le statut posé par ManyReach est un signal
                    # DÉTERMINISTE, indépendant du jugement de l'IA : quand il dit
                    # « Interested », la réponse auto part quand même, mais Rudy la
                    # voit. Les intents ALERT_ONLY ne passent jamais ici (ils ont
                    # déjà leur alerte et sortent plus haut).
                    # ⚠️ PORTE OUVERTE EXIGÉE (Rudy 13/10, cas bieresicsas). Le
                    # statut « Interested » de ManyReach est bruité : « je ne
                    # travaille qu'en local, j'ai déjà de nombreuses demandes » est
                    # un refus net, le modèle de refus part — et Rudy n'en veut PAS
                    # dans ses alertes. On n'alerte donc que si le prospect laisse
                    # une porte ouverte (il propose, demande, ou pose une question),
                    # ce qui est le cas de CSEFORMA (« je serais ravi d'échanger »)
                    # et pas des refus plats.
                    elif (_pid(reply.message_id) in _status_mids.get("Interested", set())
                          and _OPEN_DOOR_RE.search(
                              _trim_quoted_history(_strip_html(reply.body))[:1200] or "")):
                        _ctx_i = _alert_context(mr, prospect, thread, reply)
                        _hist_i = _ctx_i.pop("history", None)
                        _key_i = f"{now_utc.isoformat()}|{(reply.from_email or '').lower()}"
                        if _hist_i:
                            kvstore.set_alert_context(_key_i, {"history": _hist_i})
                        kvstore.log_action({
                            "at": now_utc.isoformat(),
                            # Date d'ARRIVEE du reply (Rudy 16/11) : `at` est l'heure
                            # de TRAITEMENT. Confondre les deux cachait qu'une reponse du
                            # 2 novembre n'etait remontee que le 16.
                            "reply_at": (reply.created_at.isoformat() if reply.created_at else None),
                            "from": reply.from_email,
                            "subject": reply.subject,
                            "intent": classification.intent,
                            "status": "🔔 ALERTE — marqué « Interested » dans ManyReach",
                            "reply": _trim_quoted_history(_strip_html(reply.body))[:2000],
                            "response": _resp_txt[:1800] if not draft.skip_send else
                                        "(pas de réponse auto — à traiter à la main)",
                            "prospect_id": (prospect.prospect_id if prospect else None),
                            "campaign_id": reply.campaign_id,
                            "prospect_email": (prospect.email if prospect else None),
                            "message_id": reply.message_id,
                            "sender_mailbox": (original_outreach.from_email
                                               if original_outreach else None),
                            "client_id": (active_client or {}).get("id"),
                            "client_name": (active_client or {}).get("name"),
                            "prospect_phone": (
                                classification.contact_phone
                                or (prospect.raw.get("phone") if prospect and prospect.raw else None)
                            ),
                            **_ctx_i,
                            "has_ctx": bool(_hist_i),
                        })
                        kvstore.mark_alerted(
                            reply.from_email, (prospect.email if prospect else ""))

                # Marquer comme traité dès que le bot a TENTÉ de gérer le reply
                # (classify + plan ont tourné). Même si l'envoi a été held en
                # review pour confidence basse, on a essayé → on ne ré-essaie
                # pas indéfiniment. Sinon les prospects en review consomment le
                # quota cron et BLOQUENT les nouveaux replies (cause du retard
                # global). Seule exception : send_held (fenêtre/cap), où il faut
                # vraiment re-essayer plus tard.
                # ⚠️ NE PAS CLASSER "TRAITÉ" UN ENVOI QUI N'A PAS EU LIEU (fix 26/08).
                # Cas aline.kinesio39 : le bot a mis le statut à jour, marqué le reply
                # comme traité… mais l'envoi avait été sauté (garde-fou anti-doublon /
                # verrou resté pris). Marqué traité = plus JAMAIS retenté → prospect
                # sans réponse, définitivement. On réessaie donc, mais de façon BORNÉE
                # (3 tentatives) pour qu'un reply "poison" ne bloque pas la file.
                _intended = bool(plan.auto_send and not draft.skip_send)
                _already = any("[DÉJÀ RÉPONDU]" in str(r) for r in results)
                _send_missing = _intended and not _sent_ok and not _already
                _give_up = False
                if _send_missing and kvstore and kvstore.kv_available():
                    _cle_retry = f"sendretry:{reply.message_id}"
                    try:
                        _tries = int(kvstore.cache_get(_cle_retry) or 0)
                    except (TypeError, ValueError):
                        _tries = 0
                    if _tries < 3:
                        try:
                            kvstore.cache_set(_cle_retry, str(_tries + 1), 6 * 3600)
                        except Exception:  # noqa: BLE001
                            pass
                        print(f"  >> Envoi non abouti (tentative {_tries + 1}/3) — on NE marque PAS traité, retry au prochain run")
                    else:
                        _give_up = True
                        print("  >> Envoi non abouti 3 fois — abandon, remonté en ERREUR pour Rudy")
                        try:
                            kvstore.log_action({
                                "at": now_utc.isoformat(),
                                # Date d'ARRIVEE du reply (Rudy 16/11) : `at` est l'heure
                                # de TRAITEMENT. Confondre les deux cachait qu'une reponse du
                                # 2 novembre n'etait remontee que le 16.
                                "reply_at": (reply.created_at.isoformat() if reply.created_at else None),
                                "from": reply.from_email,
                                "subject": reply.subject,
                                "intent": "error",
                                "status": "❌ ERREUR : réponse auto jamais partie (3 tentatives) — à traiter à la main",
                                "reply": _trim_quoted_history(_strip_html(reply.body))[:500],
                                "response": "",
                            })
                        except Exception:  # noqa: BLE001
                            pass
                attempted = ((not dry_run) and (not send_held)
                             and (not _send_missing or _give_up))
                if attempted:
                    _mark_done(reply.message_id)
                    if kvstore and kvstore.kv_available():
                        kvstore.clear_held_seen(reply.message_id)
                heavy_count += 1  # itération lourde (draft+send) consommée — c'est ELLE qui compte vis-à-vis du quota cron
                processed_count += 1

            except Exception as e:
                error_count += 1
                print(f"  ERROR processing reply: {e}")
                traceback.print_exc()
                log_entry["error"] = repr(e)
                logf.write(json.dumps(log_entry, ensure_ascii=False) + "\n")
                # ERREUR TRANSITOIRE (timeout de lecture / blip réseau ManyReach) :
                # le reply n'a PAS été marqué traité → il repasse au cron suivant et
                # se répare tout seul. Ce n'est pas actionnable par Rudy → on ne
                # pollue PAS la carte Erreurs du dashboard avec ça (on garde juste la
                # trace stdout). Si ManyReach est vraiment down, le badge "dernier
                # passage" vieillit et alerte de lui-même. Seules les VRAIES erreurs
                # (parse, 4xx, bug) restent visibles.
                _elow = str(e).lower()
                _transient = any(k in _elow for k in (
                    "timed out", "timeout", "read operation",
                    "connection error", "connection aborted", "connection reset",
                    "connecterror", "readerror", "remoteprotocolerror", "temporarily",
                ))
                # JOURNAL KV : on EXPOSE l'erreur dans le dashboard pour qu'on la
                # voie. Avant, les exceptions disparaissaient dans /tmp (éphémère
                # Vercel) → cause des "trous" silencieux du flux.
                if not _transient and kvstore is not None and kvstore.kv_available():
                    try:
                        kvstore.log_action({
                            "at": datetime.now(timezone.utc).isoformat(),
                            "from": reply.from_email,
                            "subject": reply.subject,
                            "intent": "error",
                            "status": f"❌ ERREUR : {str(e)[:200]}",
                            "reply": _trim_quoted_history(_strip_html(reply.body))[:500],
                            "response": traceback.format_exc()[-800:],
                        })
                    except Exception:  # noqa: BLE001
                        pass

        # === PILOTE PARALLELE (07/09) ===
        # Mesure du 07/09 : 92 reponses recues dans l'heure, 6 traitees. En
        # sequentiel un passage ne tient que 1 a 3 reponses (chacune enchaine des
        # appels reseau : ManyReach + le modele), donc la file ne pouvait que
        # grossir. Le travail est de l'ATTENTE reseau, pas du calcul : le traiter
        # a plusieurs multiplie le debit sans multiplier la charge machine.
        #
        # On avance par VAGUES de REPLY_WORKERS : les deux gardes d'origine
        # (quota d'iterations lourdes, budget de temps) sont reevaluees entre
        # chaque vague, donc le passage s'arrete toujours avant le timeout Vercel
        # et set_last_run tourne. _process_one gere deja ses propres erreurs ;
        # une reponse qui echoue n'empeche pas les autres.
        _WORKERS = max(1, int(os.environ.get("REPLY_WORKERS", "4")))
        if _WORKERS > 1 and len(_replies) > 1:
            from concurrent.futures import ThreadPoolExecutor
            _idx = 0
            with ThreadPoolExecutor(max_workers=_WORKERS) as _ex:
                while _idx < len(_replies):
                    if limit and heavy_count >= limit:
                        break
                    if _time_left() < 9.0:
                        print(f"  >> BUDGET TEMPS ({run_budget_s}s) — arret avant nouvelle vague")
                        break
                    _wave = _replies[_idx:_idx + _WORKERS]
                    _idx += len(_wave)
                    for _f in [_ex.submit(_process_one, _r) for _r in _wave]:
                        try:
                            _f.result()
                        except Exception as _we:  # noqa: BLE001
                            print(f"  !! erreur non rattrapee sur une reponse : {_we}")
        else:
            for reply in _replies:
                if limit and heavy_count >= limit:
                    break
                if _time_left() < 9.0:
                    print(f"  >> BUDGET TEMPS ({run_budget_s}s) — arret avant nouvelle iteration")
                    break
                _process_one(reply)

    if kvstore and kvstore.kv_available():
        kvstore.set_last_run(datetime.now(timezone.utc).isoformat())

    print()
    print("─" * 80)
    print(
        f"Done. processed={processed_count}  skipped_already_done={skipped_count}  "
        f"errors={error_count}"
    )
    if mailinblack_pending:
        print()
        print("─" * 80)
        print(f"⚠  {len(mailinblack_pending)} MailInBlack en attente de TON clic manuel :")
        print("─" * 80)
        for item in mailinblack_pending:
            print(f"  • Va dans la boîte  {item['destination_mailbox']}")
            print(f"    Cherche le mail de  {item['challenge_from']}")
            print(f"    Sujet               {item['subject']}")
            print(f"    Reçu le             {item['createdAt']}")
            print(f"    → Clique le bouton 'Un clic pour délivrer votre email !'")
            print()
        print("(Cette étape sera automatisée quand on aura Gmail/IMAP API en place.)")
    print(f"Full log: {log_file}")
    if dry_run:
        print("Mode: DRY-RUN — aucune écriture vers ManyReach. Relance avec --no-dry-run pour exécuter.")
    return 0 if error_count == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
