"""Dashboard Vercel — réglages, suivi des actions, bouton stop/start.

Page unique servie sur l'URL Vercel. Lit/écrit l'état dans Vercel KV.
Protection simple : si DASHBOARD_KEY est défini, exige ?key=... dans l'URL.

GET  /            → la page HTML
POST / (form)     → actions : toggle on/off, sauver des réglages
"""
from http.server import BaseHTTPRequestHandler
import html
import json
import os
import re
import sys
import time as _time
import urllib.parse
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import kvstore  # noqa: E402


def _check_key(query: dict) -> bool:
    key = os.environ.get("DASHBOARD_KEY")
    if not key:
        return True  # pas de protection configurée
    # Comparaison à temps constant : `==` s'arrête au premier caractère faux,
    # ce qui laisse deviner la clé caractère par caractère en mesurant le délai.
    import hmac
    return hmac.compare_digest(
        query.get("key", [""])[0].encode("utf-8"), key.encode("utf-8"))


def _js(valeur) -> str:
    """Valeur injectée comme chaîne JavaScript DANS un attribut HTML (onclick,
    onsubmit). html.escape seul ne suffit pas : le navigateur décode `&#x27;`
    en apostrophe AVANT d'exécuter le script, donc une adresse comme
    o'brien@x.fr cassait la chaîne (confirmation jamais affichée), et une
    adresse forgée pouvait y glisser du code. On écrit donc un littéral JSON
    (guillemets doubles, tout échappé), puis on l'échappe pour l'attribut."""
    return html.escape(json.dumps(str(valeur if valeur is not None else ""), ensure_ascii=True))


_INTENT_FR = {
    "meeting_confirmed": ("RDV confirmé", "#15803d"),
    "interested_warm": ("Intéressé chaud", "#16a34a"),
    "interested_lukewarm": ("Intéressé tiède", "#65a30d"),
    "ask_more_info": ("Demande d'infos", "#0891b2"),
    "objection_price": ("Objection prix", "#d97706"),
    "objection_timing": ("Pas le moment", "#d97706"),
    "objection_already_have_solution": ("Déjà équipé", "#b45309"),
    "objection_reasoned": ("Objection argumentée", "#9a3412"),
    "wrong_person_redirect": ("Mauvaise personne", "#7c3aed"),
    "not_interested_polite": ("Pas intéressé", "#dc2626"),
    "unsubscribe": ("Désinscription", "#991b1b"),
    "legal_request": ("⚖️ RGPD / juridique — répondre sous 1 mois", "#7f1d1d"),
    "hostile": ("Hostile", "#991b1b"),
    "bounce_or_auto": ("Auto/Bounce", "#94a3b8"),
    "mailinblack_pending": ("MailInBlack", "#a855f7"),
}


# Compte par défaut "MOI" (Rudy) auto-créé au 1er chargement si aucun client
# n'existe. offer_context et signature VIDES = drafting historique 100% inchangé
# (draft.md / training_examples / contexte GrowPulser restent la voie par défaut).
# Rudy peut tout éditer ensuite dans la section "Comptes clients".
DEFAULT_CLIENT_SEED = {
    "id": "moi",
    "name": "Webmarketing Conseil",
    "contact_email": "contact@webmarketing-conseil.fr",
    "description": (
        "Rudy Viard, Webmarketing Conseil : conseil webmarketing, cold email, "
        "audits SEO/digital, et ses outils GrowPulser (publication automatique de "
        "contenus sur les reseaux sociaux avec IA) et GrowPoster. Campagnes "
        "envoyees en son nom propre, pas pour un client tiers."
    ),
    # Adresses d'envoi connues (vues dans les threads). Le bot en apprend d'autres
    # tout seul + tu peux en ajouter. C'est le signal de tri quand tu auras 2+ comptes.
    "mailboxes": ["rviard@hiwebmarketing.fr", "rudy@x-webmarketing.fr"],
    "campaigns": ["98002", "13754"],
    "offer_context": "",   # VIDE volontairement → réponses aux négatifs inchangées
    "signature": "",
    "is_default": True,
}


def _time_fr(iso: str) -> str:
    """Affiche les timestamps en HEURE DE PARIS (le KV stocke en UTC mais Rudy
    lit en local). Évite la confusion 'rien depuis 12h' alors qu'en UTC c'est OK."""
    try:
        dt = datetime.fromisoformat(iso)
        try:
            from zoneinfo import ZoneInfo
            dt = dt.astimezone(ZoneInfo("Europe/Paris"))
        except Exception:
            pass
        return dt.strftime("%d/%m %H:%M")
    except Exception:
        return iso[:16].replace("T", " ")


_MOIS_COURT = ("janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.",
               "août", "sept.", "oct.", "nov.", "déc.")


def _time_fr_jour(jour_iso: str) -> str:
    """« 2027-01-15 » → « 15 janv. 2027 ». Une relance programmée se lit en
    jours, pas en heures."""
    try:
        a, m, j = int(jour_iso[:4]), int(jour_iso[5:7]), int(jour_iso[8:10])
        return f"{j} {_MOIS_COURT[m - 1]} {a}"
    except (ValueError, IndexError):
        return str(jour_iso)[:10]


# Intents qui correspondent à une VRAIE réponse de prospect (≠ bounce/auto, ≠
# entrées système : erreurs, diagnostics, run manuel, orphelins, accusé-réception).
_NEG_INTENTS = {
    "not_interested_polite", "objection_already_have_solution",
    "objection_price", "unsubscribe", "hostile",
}
_POS_INTENTS = {
    "interested_warm", "interested_lukewarm", "ask_more_info", "meeting_confirmed",
}
# objection_timing ("plus tard"), objection_reasoned (décline en argumentant) et
# wrong_person_redirect = ni positif ni négatif, mais comptent comme réponse reçue.
_REAL_REPLY_INTENTS = _NEG_INTENTS | _POS_INTENTS | {
    "objection_timing", "objection_reasoned", "wrong_person_redirect"}


def _perf_30d(actions: list, now=None) -> dict:
    """Suivi de perf sur 30 jours, dédupliqué PAR PROSPECT (email).

    - réponses reçues = nb de prospects uniques ayant répondu (hors bounce/auto).
    - négatives / positives = selon l'intent EFFECTIF du prospect (meeting_confirmed
      s'il existe dans son historique, sinon son dernier intent réel).
    - RDV bookés = prospects avec un meeting_confirmed.
    NB : borné par le log KV (cap MAX_LOG_ENTRIES) — si le volume dépasse ce cap
    sur 30 j, les plus anciennes entrées ne sont plus comptées.
    """
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz

    now = now or _dt.now(_tz.utc)
    cutoff = now - _td(days=30)

    by_email: dict[str, list] = {}
    for a in actions:
        intent = a.get("intent", "")
        if intent not in _REAL_REPLY_INTENTS:
            continue
        email = (a.get("from") or "").lower().strip()
        if not email:
            continue
        at = a.get("at", "")
        try:
            t = _dt.fromisoformat(at)
            if t.tzinfo is None:
                t = t.replace(tzinfo=_tz.utc)
            if t < cutoff:
                continue
        except (ValueError, TypeError):
            pass  # timestamp illisible → on garde par sécurité
        by_email.setdefault(email, []).append((at, intent))

    received = len(by_email)
    negative = positive = meetings = 0
    for email, items in by_email.items():
        items.sort(key=lambda x: x[0], reverse=True)
        has_meeting = any(i[1] == "meeting_confirmed" for i in items)
        effective = "meeting_confirmed" if has_meeting else items[0][1]
        if has_meeting:
            meetings += 1
        if effective in _POS_INTENTS:
            positive += 1
        elif effective in _NEG_INTENTS:
            negative += 1
    return {
        "received": received,
        "negative": negative,
        "positive": positive,
        "meetings": meetings,
    }


# === CMACLIM : cibles structurellement mortes (audit 11-12/09/2026) ===
# Académies : MTA central education.gouv.fr rejette nos émetteurs en bloc
# (« your access to submit messages has been rejected ») + les écoles publiques
# n'achètent pas leurs équipements (mairie/département/région décident).
CMACLIM_DEAD_DOMAINS = [
    "ac-aix-marseille.fr", "ac-amiens.fr", "ac-besancon.fr", "ac-bordeaux.fr",
    "ac-caen.fr", "ac-clermont.fr", "ac-corse.fr", "ac-creteil.fr", "ac-dijon.fr",
    "ac-grenoble.fr", "ac-guadeloupe.fr", "ac-guyane.fr", "ac-lille.fr",
    "ac-limoges.fr", "ac-lyon.fr", "ac-martinique.fr", "ac-mayotte.fr",
    "ac-montpellier.fr", "ac-nancy-metz.fr", "ac-nantes.fr", "ac-nice.fr",
    "ac-normandie.fr", "ac-orleans-tours.fr", "ac-paris.fr", "ac-poitiers.fr",
    "ac-reims.fr", "ac-rennes.fr", "ac-reunion.fr", "ac-rouen.fr",
    "ac-strasbourg.fr", "ac-toulouse.fr", "ac-versailles.fr",
    "education.gouv.fr", "gouv.fr", "finances.gouv.fr", "dgfip.finances.gouv.fr",
    "interieur.gouv.fr", "gendarmerie.interieur.gouv.fr", "france-services.gouv.fr",
]
# Adresses prouvées invalides par NDR (audit du 12/09 — « user unknown »,
# comptes inexistants, artefacts de scraping). Jamais retirées de la base :
# la blacklist les neutralise, réimport compris.
CMACLIM_DEAD_EMAILS = [
    "a0mairie-marillaclefranc@wanadoo.fr", "aurence.ben-zaied@strasbourg.eu",
    "13h30-16h30ecole.montmorot@ac-besancon.fr", "admin.ent.berlioz@ac-strasbourg.fr",
    "63ce.0770708b@ac-creteil.fr", "75mairie@ville-lespontsdece.fr",
    "48mairiepince72@orange.fr", "0441675g@ac-nantes.fr",
    "02.37.42.48.92vesgreasfootball@wanadoo.fr", "alexia.boudry@btpcfa-hautsdefrance.fr",
    "adjoint-direction@marnymomes.com", "bebe.continiuum@gmail.com",
    "24-l.hersan@ville-nogentsurmarne.fr", "contact@saltuscampus.fr",
    "a.guitton@mirmande.org", "32mairie.rhodon@wanadoo.fr",
    "14ce.0770714h@ac-creteil.fr", "06.23.30.85.26annick.osinski@orange.fr",
    "concertation-vdc@cc-sources-lac-annecy.com", "96mairie@uxegney.fr",
    "cdif.digne-les-bains@dgfip.finances.gouv.fr", "0860047@ac-poitiers.fr",
    "contact@lesptitsphenomenes.com", "contact@la-joie-de-vivre.com",
    "93j.naboulet@orange.fr", "contact@mairie-rousset.fr", "alain.rivoal@laposte.fr",
    "aadi.diag@orange.fr", "ai1ec-12279@ville-contes.net", "agencefloirac@hotmail.fr",
    "agentsecumunicipale@louvroil.fr", "contact@lespetitskiwis.fr",
    "autorisation-urbanisme@doissat.fr", "3cmairie.gron.18@wanadoo.fr",
    "abrina.des.jardins@gmail.com", "adl.lapasserelle@ovh.fr", "asssolivres@yahoo.fr",
    "a.grellier@lafocss.org", "13h30-16h30maternelle.montmorot@ac-besancon.fr",
    "adjoint4@lourmarin.com", "01familles@free.fr", "ca-cormeroyal@ca-cmds.fr",
    "accueil@sappey-mairie.fr", "terresdebresse.fr-a.brouard@terresdebresse.fr",
    "sarl.lesetoiles@yahoo.com", "aurelie.t@stac-cantaltour.com",
]

ALERT_INTENTS = {
    "interested_warm", "interested_lukewarm", "ask_more_info",
    "meeting_confirmed", "objection_timing", "objection_reasoned",
    "legal_request",  # RGPD / CNIL / mise en demeure (Rudy 15/12/2026)
}

_MONTHS_FR = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet",
              "août", "septembre", "octobre", "novembre", "décembre"]


def _monthly_stats(actions: list, now=None) -> dict:
    """Agrège 30 jours de réponses (dédupliquées par prospect) pour le reporting.
    `actions` doit déjà être filtré sur le bon client. Retourne des compteurs."""
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    now = now or _dt.now(_tz.utc)
    cutoff = now - _td(days=30)
    def _in_window(at: str) -> bool:
        try:
            t = _dt.fromisoformat(at)
            if t.tzinfo is None:
                t = t.replace(tzinfo=_tz.utc)
            return t >= cutoff
        except (ValueError, TypeError):
            return True  # timestamp illisible → on garde par sécurité

    by_email: dict[str, list] = {}
    camp_of: dict[str, str] = {}   # email prospect -> id de campagne
    transmis = 0
    for a in actions:
        intent = a.get("intent", "")
        if intent == "handoff" and _in_window(a.get("at", "")):
            transmis += 1  # prospect transmis au client (déjà dédup à l'écriture)
            continue
        if intent not in _REAL_REPLY_INTENTS:
            continue
        em = (a.get("from") or "").lower().strip()
        if not em:
            continue
        if not _in_window(a.get("at", "")):
            continue
        by_email.setdefault(em, []).append((a.get("at", ""), intent))
        # Campagne du prospect (pour l'analyse PAR CAMPAGNE du reporting).
        _c = str(a.get("campaign_id") or a.get("origin_campaign_id") or "").strip()
        if _c and em not in camp_of:
            camp_of[em] = _c
    by_camp: dict[str, dict] = {}
    g = {"received": len(by_email), "positive": 0, "negative": 0, "meetings": 0,
         "timing": 0, "wrong": 0, "warm": 0, "lukewarm": 0, "info": 0,
         "refus": 0, "already": 0, "price": 0, "unsub": 0, "hostile": 0,
         "transmis": transmis}
    _map = {"interested_warm": "warm", "interested_lukewarm": "lukewarm",
            "ask_more_info": "info", "not_interested_polite": "refus",
            "objection_already_have_solution": "already", "objection_price": "price",
            "unsubscribe": "unsub", "hostile": "hostile"}
    for _em, items in by_email.items():
        items.sort(key=lambda x: x[0], reverse=True)
        has_meeting = any(i[1] == "meeting_confirmed" for i in items)
        eff = "meeting_confirmed" if has_meeting else items[0][1]
        if has_meeting:
            g["meetings"] += 1
        if eff in _POS_INTENTS:
            g["positive"] += 1
        elif eff in _NEG_INTENTS:
            g["negative"] += 1
        if eff == "objection_timing":
            g["timing"] += 1
        if eff == "wrong_person_redirect":
            g["wrong"] += 1
        if eff in _map:
            g[_map[eff]] += 1
        # --- Détail PAR CAMPAGNE (retour Rudy 26/08 : le bilan doit nommer les
        # campagnes qui marchent et celles à optimiser, pas rester générique) ---
        _c = camp_of.get(_em)
        if _c:
            _cs = by_camp.setdefault(_c, {"received": 0, "positive": 0, "negative": 0,
                                          "already": 0, "price": 0, "refus": 0, "unsub": 0})
            _cs["received"] += 1
            if eff in _POS_INTENTS:
                _cs["positive"] += 1
            elif eff in _NEG_INTENTS:
                _cs["negative"] += 1
            # Motif du négatif, PAR campagne : sans ça l'IA infère des chiffres
            # qui n'existent pas (elle avait écrit « 9 déjà équipés » pour 11 réels).
            if eff == "objection_already_have_solution":
                _cs["already"] += 1
            elif eff == "objection_price":
                _cs["price"] += 1
            elif eff == "not_interested_polite":
                _cs["refus"] += 1
            elif eff in ("unsubscribe", "hostile"):
                _cs["unsub"] += 1
    for _c, _cs in by_camp.items():
        _cs["pos_rate"] = (_cs["positive"] / _cs["received"]) if _cs["received"] else 0.0
    g["by_campaign"] = by_camp
    g["pos_rate"] = (g["positive"] / g["received"]) if g["received"] else 0.0
    return g


def _report_sections(g: dict) -> dict:
    """Sections du bilan (règles) : ce qui a fonctionné / ce qui a moins marché /
    nos prochaines actions. 'next' = actions de L'AGENCE (1re pers. pluriel),
    jamais une to-do adressée au client. Repli si l'IA n'est pas dispo."""
    worked: list[str] = []
    issues: list[str] = []
    nxt: list[str] = []
    r = g["received"]
    if r == 0:
        issues.append("Aucune réponse enregistrée sur la période.")
        nxt.append("Nous vérifions le volume d'envoi et la délivrabilité, puis "
                   "relançons la diffusion pour générer des réponses.")
        return {"worked": worked, "issues": issues, "next": nxt}
    tx = int(round(g["pos_rate"] * 100))
    # Ce qui a fonctionné
    if g["positive"]:
        worked.append(f"{g['positive']} contact(s) réellement intéressé(s).")
    if g.get("transmis"):
        worked.append(f"{g['transmis']} prospect(s) qualifié(s) transmis pour "
                      "prise de contact directe.")
    if g["pos_rate"] >= 0.20:
        worked.append(f"Bon taux d'intérêt : {tx}% des réponses sont positives.")
    elif g["positive"]:
        worked.append(f"Un taux d'intérêt de {tx}% qui donne une base à consolider.")
    if g["timing"]:
        worked.append(f"{g['timing']} contact(s) « à recontacter plus tard » : un "
                      "potentiel à réactiver au bon moment.")
    if not worked:
        worked.append("Des réponses reçues qui permettent d'affiner la cible.")
    # Ce qui a moins bien marché (détail des négatifs)
    negbits = []
    if g["already"]:
        negbits.append(f"{g['already']} « déjà équipé »")
    if g["price"]:
        negbits.append(f"{g['price']} frein budget")
    if g["refus"]:
        negbits.append(f"{g['refus']} sans besoin exprimé")
    if g["unsub"] + g["hostile"]:
        negbits.append(f"{g['unsub'] + g['hostile']} désinscription(s)")
    if negbits:
        issues.append("Réponses négatives : " + ", ".join(negbits) + ".")
    if g["already"] and g["already"] >= max(2, g["negative"] // 2):
        issues.append("L'objection « déjà équipé » domine : une partie de la cible "
                      "est déjà pourvue sur ce besoin.")
    if r >= 5 and g["pos_rate"] < 0.15:
        issues.append("Le taux d'intérêt reste à améliorer sur cette cible.")
    if not issues:
        issues.append("Pas de point bloquant marquant ce mois-ci.")
    # Suggestions d'actions (agence → client)
    if g["positive"]:
        nxt.append(f"Nous relançons les {g['positive']} contact(s) intéressé(s) "
                   "cette semaine pour les faire avancer et vous les transmettre.")
    if g["timing"]:
        nxt.append(f"Nous programmons la relance des {g['timing']} contact(s) "
                   "« plus tard » au moment opportun.")
    if g["already"] and g["already"] >= max(2, g["negative"] // 2):
        nxt.append("Nous ajustons le ciblage et l'accroche pour réduire les "
                   "« déjà équipé » et toucher des comptes plus en demande.")
    elif r >= 5 and g["pos_rate"] < 0.15:
        nxt.append("Nous testons une nouvelle accroche pour améliorer le taux "
                   "d'intérêt le mois prochain.")
    if not nxt:
        nxt.append("Nous poursuivons la diffusion et le suivi des contacts engagés.")
    return {"worked": worked, "issues": issues, "next": nxt}


def _llm_report_sections(client: dict, g: dict, camp_names: dict | None = None) -> dict | None:
    """Version IA (Haiku) des 3 sections, mieux contextualisée. None si indispo →
    repli sur _report_sections. Cadrage STRICT : bilan d'une agence à SON client,
    'next' à la 1re personne du pluriel, jamais d'impératif adressé au client."""
    try:
        import anthropic
        key = os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            return None
        offer = (client.get("description") or "").strip()
        stats_txt = (
            f"reponses={g['received']}, interesses={g['positive']}, "
            f"prospects_transmis={g.get('transmis', 0)}, a_recontacter={g['timing']}, "
            f"negatifs={g['negative']} (deja_equipe={g['already']}, "
            f"budget={g['price']}, sans_besoin={g['refus']}, "
            f"desinscriptions={g['unsub'] + g['hostile']}), "
            f"taux_interet={int(round(g['pos_rate']*100))}%"
        )
        # DETAIL PAR CAMPAGNE : le bilan doit NOMMER les campagnes qui marchent et
        # celles a optimiser (retour Rudy 26/08 : "parle de campagnes specifiques").
        _cn = camp_names or {}
        _rows = []
        for _cid, _cs in sorted((g.get("by_campaign") or {}).items(),
                                key=lambda kv: kv[1].get("received", 0), reverse=True)[:8]:
            if _cs.get("received", 0) < 3:
                continue  # trop peu de donnees pour conclure quoi que ce soit
            _nm = str(_cn.get(str(_cid)) or ("campagne " + str(_cid)))
            _det = ", ".join(x for x in [
                ("%d deja equipes" % _cs["already"]) if _cs.get("already") else "",
                ("%d budget" % _cs["price"]) if _cs.get("price") else "",
                ("%d sans besoin" % _cs["refus"]) if _cs.get("refus") else "",
                ("%d desinscriptions" % _cs["unsub"]) if _cs.get("unsub") else "",
            ] if x)
            _rows.append('"%s" : %d reponses, %d interesses (%d%%), %d negatifs%s' % (
                _nm, _cs["received"], _cs["positive"],
                int(round(_cs.get("pos_rate", 0) * 100)), _cs["negative"],
                (" (dont " + _det + ")") if _det else ""))
        camp_txt = "\n".join("- " + r for r in _rows) if _rows else "(pas assez de donnees par campagne)"

        sys = (
            "Tu rediges le BILAN MENSUEL qu'une agence de prospection envoie a SON "
            "client. A partir des chiffres, produis 3 listes courtes en francais :\n"
            "- worked : ce qui a FONCTIONNE. NOMME les campagnes les plus "
            "performantes avec leur taux d'interet reel. Factuel, sans exagerer.\n"
            "- issues : ce qui a MOINS bien marche. NOMME les campagnes en retrait "
            "et dis en quoi (taux d'interet bas, beaucoup de 'deja equipe', "
            "desinscriptions...). Lucide, jamais alarmiste.\n"
            "- next : des SUGGESTIONS D'ACTIONS concretes et SPECIFIQUES. Chaque "
            "suggestion doit s'appuyer sur un chiffre ou une campagne NOMMEE du "
            "bilan (ex. 'la campagne X plafonne a 12% d'interet contre 44% pour Y : "
            "nous y testons une accroche reprise de Y').\n"
            "INTERDIT ABSOLU dans next, ce sont des banalites creuses : 'affiner le "
            "ciblage', 'renouveler les segments', 'proposer une nouvelle liste', "
            "'optimiser les messages', 'poursuivre nos efforts', 'maintenir la "
            "relation'. Si tu n'as rien de specifique et chiffre a dire, ecris "
            "MOINS d'items (1 seul suffit).\n"
            "TOUJOURS a la 1re personne du pluriel ('Nous...'). INTERDIT : tout "
            "imperatif adresse au client ('faites', 'relancez', 'analysez', "
            "'testez') : le client ne doit AVOIR AUCUNE tache a faire.\n"
            "NE PARLE JAMAIS de 'rendez-vous' ni de 'RDV' (donnee non fiable). "
            "Parle de contacts interesses et de prospects transmis.\n"
            "Chaque item = une phrase concrete. N'invente AUCUN chiffre et AUCUN "
            "nom de campagne absent des donnees. Reponds "
            'UNIQUEMENT en JSON : {"worked":[...],"issues":[...],"next":[...]}.'
        )
        user = ("Offre du client : " + (offer or "non precisee") + "\n"
                + "Chiffres du mois : " + stats_txt + "\n"
                + "Detail par campagne :\n" + camp_txt)
        ca = anthropic.Anthropic(api_key=key, max_retries=2)
        msg = ca.messages.create(
            model="claude-haiku-5-5",
            max_tokens=800,
            thinking={"type": "disabled"},
            system=sys,
            messages=[{"role": "user", "content": user}],
        )
        raw = next((b.text for b in msg.content if getattr(b, "type", "") == "text"), "").strip()
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```\s*$", "", raw)
        data = json.loads(raw)
        out = {}
        for k in ("worked", "issues", "next"):
            out[k] = [str(x).strip() for x in (data.get(k) or []) if str(x).strip()]
        if not any(out.values()):
            return None
        # Filet anti-impératif : si un item de 'next' commence par un impératif
        # adressé au client, on jette la version IA (repli règles plus sûr).
        _bad = ("faites", "relancez", "analysez", "testez", "vérifiez", "pensez",
                "ajoutez", "envoyez", "mettez", "contactez")
        if any(i.lower().lstrip("- ").startswith(_bad) for i in out["next"]):
            return None
        # FILET ANTI-BANALITÉ (retour Rudy 26/08 : « tes suggestions sont nulles et
        # bullshit »). On SUPPRIME les items creux au lieu de les afficher : mieux
        # vaut 1 suggestion concrète que 3 phrases de consultant.
        _creux = (
            "affiner le ciblage", "affinerons le ciblage", "renouveler les segments",
            "renouvellement des segments", "nouvelle liste", "optimiser les messages",
            "poursuivre nos efforts", "poursuivrons nos efforts", "maintenir la relation",
            "maintenir le rythme", "continuer sur cette lancée", "ajuster le ciblage",
            "améliorer la performance", "séquence automatisée",
        )
        out["next"] = [i for i in out["next"]
                       if not any(c in i.lower() for c in _creux)]
        # Aucune mention de RDV (chiffre non fiable) → sinon repli règles.
        _all = " ".join(out["worked"] + out["issues"] + out["next"]).lower()
        if "rendez-vous" in _all or "rendez vous" in _all or " rdv" in _all:
            return None
        return out
    except Exception:  # noqa: BLE001
        return None


def _report_month_label(now=None) -> str:
    from datetime import datetime as _dt, timezone as _tz
    now = now or _dt.now(_tz.utc)
    try:
        from zoneinfo import ZoneInfo
        now = now.astimezone(ZoneInfo("Europe/Paris"))
    except Exception:  # noqa: BLE001
        pass
    return f"{_MONTHS_FR[now.month - 1]} {now.year}"


def _report_text(client: dict, g: dict, sections: dict, now=None) -> str:
    """Version TEXTE simple (repli si le HTML riche ne colle pas / mailto)."""
    mois = _report_month_label(now)
    tx = int(round(g["pos_rate"] * 100))
    L = [
        f"Objet : Bilan de votre prospection - {mois}", "",
        "Bonjour,", "",
        f"Voici le bilan de votre campagne de prospection pour {mois}.", "",
        "LES CHIFFRES DU MOIS",
        f"- Réponses reçues : {g['received']}",
        f"- Contacts intéressés : {g['positive']}",
        f"- Prospects transmis : {g.get('transmis', 0)}",
        f"- À recontacter plus tard : {g['timing']}",
        f"- Réponses négatives : {g['negative']}",
        f"- Taux d'intérêt : {tx}%", "",
        "CE QUI A FONCTIONNÉ",
    ]
    L += [f"- {x}" for x in sections["worked"]]
    L += ["", "CE QUI A MOINS BIEN MARCHÉ"]
    L += [f"- {x}" for x in sections["issues"]]
    L += ["", "SUGGESTIONS D'ACTIONS"]
    L += [f"- {x}" for x in sections["next"]]
    L += ["", "Je reste à votre disposition pour en discuter.", "",
          "Bien à vous,", "Rudy Viard", "Webmarketing Conseil"]
    return "\n".join(L)


def _report_html(client: dict, g: dict, sections: dict, now=None) -> str:
    """Version HTML « jolie », styles INLINE (survit au copier-coller Gmail)."""
    mois = html.escape(_report_month_label(now))
    e = html.escape
    tx = int(round(g["pos_rate"] * 100))

    def _stat(label, val, color):
        return (
            '<td style="padding:12px 10px;border:1px solid #e8e3d8;'
            'background:#fff;text-align:center;width:25%">'
            f'<div style="font-size:26px;font-weight:700;color:{color};'
            f'font-family:Georgia,serif;line-height:1">{val}</div>'
            f'<div style="font-size:10px;color:#8c8678;text-transform:uppercase;'
            f'letter-spacing:.05em;margin-top:5px">{e(label)}</div></td>'
        )

    def _block(title, items, color):
        lis = "".join(
            f'<li style="margin:5px 0;color:#333">{e(x)}</li>' for x in items
        )
        return (
            f'<h3 style="font-size:14px;color:{color};margin:20px 0 6px;'
            f'font-family:Arial,sans-serif">{title}</h3>'
            f'<ul style="margin:0;padding-left:20px;font-size:13.5px;'
            f'line-height:1.5">{lis}</ul>'
        )

    return (
        '<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;'
        'color:#2b2823;line-height:1.55;max-width:620px">'
        '<p>Bonjour,</p>'
        f'<p>Voici le bilan de votre campagne de prospection pour <strong>{mois}</strong>.</p>'
        '<table style="border-collapse:collapse;width:100%;margin:14px 0">'
        f'<tr>{_stat("Réponses reçues", g["received"], "#b3742f")}'
        f'{_stat("Intéressés", g["positive"], "#2e7d52")}'
        f'{_stat("Prospects transmis", g.get("transmis", 0), "#0d7a5f")}'
        f'{_stat("Négatives", g["negative"], "#c0392b")}</tr></table>'
        f'<p style="color:#5c574c;font-size:13.5px">Soit <strong>{tx}%</strong> '
        f'de contacts intéressés sur les réponses reçues.</p>'
        + _block("✅ Ce qui a fonctionné", sections["worked"], "#2e7d52")
        + _block("⚠️ Ce qui a moins bien marché", sections["issues"], "#c0392b")
        + _block("➡️ Suggestions d'actions", sections["next"], "#26509e")
        + '<p style="margin-top:18px">Je reste à votre disposition pour en discuter.</p>'
        '<p style="margin-top:12px">Bien à vous,<br><strong>Rudy Viard</strong>'
        '<br>Webmarketing Conseil</p></div>'
    )


def _internal_tips(g: dict) -> list[str]:
    """Conseils TACTIQUES pour Rudy (opérateur) — jamais envoyés au client.
    Impératifs OK. Repli si l'IA n'est pas dispo."""
    r = g["received"]
    if r == 0:
        return ["Vérifie que les campagnes tournent, le warmup des adresses et la "
                "délivrabilité (SPF/DKIM/DMARC) avant de conclure sur les résultats."]
    tips: list[str] = []
    if r < 20:
        tips.append("Volume de réponses faible : augmente les envois pour des "
                    "conclusions plus fiables.")
    if g["pos_rate"] < 0.15:
        tips.append("Teste un objet plus court et une 1re ligne centrée sur un "
                    "bénéfice concret (évite de te présenter en ouverture).")
    if g["already"] and g["already"] >= max(2, g["negative"] // 2):
        tips.append("Resserre le ciblage vers des comptes moins matures / en "
                    "structuration pour réduire les « déjà équipé ».")
    if g["refus"] and g["refus"] >= max(3, g["negative"] // 2):
        tips.append("Reformule la proposition de valeur autour d'un problème "
                    "précis et douloureux du secteur visé.")
    if g["unsub"] + g["hostile"] >= 3:
        tips.append("Espace les relances et nettoie la liste : le taux de "
                    "désinscription pèse sur la délivrabilité.")
    if g["timing"]:
        tips.append("Mets en place une relance douce automatique pour les "
                    "« plus tard » (J+60 / J+90).")
    if g["positive"]:
        tips.append("Ajoute un cas client chiffré dans la relance des intéressés "
                    "pour accélérer la transformation.")
    if not tips:
        tips.append("Duplique l'angle des messages qui génèrent le plus d'intérêt "
                    "et documente ce qui marche.")
    return tips


def _llm_internal_tips(client: dict, g: dict) -> list[str] | None:
    """Conseils tactiques par l'IA (Haiku) pour l'opérateur. None si indispo."""
    try:
        import anthropic
        key = os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            return None
        offer = (client.get("description") or "").strip()
        stats_txt = (
            f"reponses={g['received']}, interesses={g['positive']}, "
            f"transmis={g.get('transmis', 0)}, a_recontacter={g['timing']}, "
            f"negatifs={g['negative']} (deja_equipe={g['already']}, budget={g['price']}, "
            f"sans_besoin={g['refus']}, desinscriptions={g['unsub'] + g['hostile']}), "
            f"taux_interet={int(round(g['pos_rate']*100))}%"
        )
        sys = (
            "Tu es un expert du cold email B2B. À partir des chiffres du mois d'une "
            "campagne, donne 3 à 5 CONSEILS TACTIQUES concrets à l'OPÉRATEUR de la "
            "campagne (pas au client final) pour améliorer les résultats le mois "
            "prochain : ciblage/ICP, objet, accroche, structure de séquence, "
            "délivrabilité, formulation de l'offre. Impératif accepté, une phrase "
            "actionnable par conseil, en français. N'invente aucun chiffre. Réponds "
            'UNIQUEMENT en JSON : {"tips": ["...", "..."]}.'
        )
        user = f"Offre pitchée : {offer or 'non precisee'}\nChiffres du mois : {stats_txt}"
        ca = anthropic.Anthropic(api_key=key, max_retries=2)
        msg = ca.messages.create(
            model="claude-haiku-5-5", max_tokens=650,
            thinking={"type": "disabled"},
            system=sys, messages=[{"role": "user", "content": user}],
        )
        raw = next((b.text for b in msg.content if getattr(b, "type", "") == "text"), "").strip()
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```\s*$", "", raw)
        tips = [str(x).strip() for x in (json.loads(raw).get("tips") or []) if str(x).strip()]
        return tips or None
    except Exception:  # noqa: BLE001
        return None


def _handoff_email_html(company: str, detail_line: str, contact_line: str,
                        campaign: str, message: str, history: list | None = None) -> str:
    """Bel email de TRANSFERT client (styles inline, survit au copier-coller
    Gmail/Thunderbird). En-tête, Société/Contact/Campagne, HISTORIQUE COMPLET des
    échanges, puis « à faire de votre côté » en bloc beige. Tout wrappe dans le
    cadre (word-break) → plus de débordement."""
    from src.classifier import readable_text as _rt

    def e(s):  # décode les entités (&eacute;, &amp;#233;…) PUIS échappe
        return html.escape(_rt(str(s)))

    message = _rt(message or "")
    _wrap = "word-break:break-word;overflow-wrap:anywhere"
    _lab = ("padding:11px 16px;border-bottom:1px solid #eee4d0;font-family:Arial,sans-serif;"
            "font-size:10px;letter-spacing:.08em;text-transform:uppercase;color:#a89066;"
            "vertical-align:top;width:92px")
    _val = ("padding:11px 16px;border-bottom:1px solid #eee4d0;font-family:Georgia,"
            f"'Times New Roman',serif;font-size:15px;color:#2b2823;{_wrap}")
    soc = e(company or "(société non renseignée)")
    if detail_line:
        soc += f' <span style="color:#8c8678;font-size:13px">- {e(detail_line)}</span>'
    rows = (
        f'<tr><td style="{_lab}">Société</td><td style="{_val}">{soc}</td></tr>'
        f'<tr><td style="{_lab}">Contact</td><td style="{_val}">{e(contact_line)}</td></tr>'
    )
    if campaign:
        rows += f'<tr><td style="{_lab}">Campagne</td><td style="{_val}">{e(campaign)}</td></tr>'

    # Historique : LA CONVERSATION COMPLÈTE (prospect ET nos messages).
    # ⚠️ On montrait avant UNIQUEMENT les réponses du prospect (commit c757bbe) :
    # illisible pour le client, qui recevait des phrases hors contexte ("Merci pour
    # ces précisions", "qui me dit que ça sera pas pareil avec vous ?") sans savoir
    # à quoi elles répondaient (retour Rudy 25/08). On remet donc les deux côtés.
    # ANTI-BRUIT : les relances de campagne sont identiques mot pour mot et
    # reviennent 3-4 fois dans un fil → on ne garde que la 1re occurrence de chaque
    # texte, sinon le client lit 4 fois le même cold mail.
    hist = []
    _seen_txt = set()
    for h in (history or []):
        _norm = " ".join(str(h.get("text") or "").split())[:180].lower()
        _key = (str(h.get("who") or "").lower(), _norm)
        if not _norm or _key in _seen_txt:
            continue
        _seen_txt.add(_key)
        hist.append(h)
    if not hist and message:
        hist = [{"who": "Prospect", "when": "", "text": message}]
    _items = []
    for h in hist:
        who = e(str(h.get("who") or ""))
        when = e(str(h.get("when") or ""))
        # PLUS AUCUNE COUPE (Rudy 10/11) : nos messages étaient tronqués à 240
        # caracteres avec un « [...] ». Le recap d'un prospect sert a comprendre
        # l'echange et a le transmettre au client — un message coupe en plein
        # milieu oblige a rouvrir ManyReach, ce qui lui retire sa raison d'etre.
        _raw = str(h.get("text") or "")
        txt = e(_raw).replace("\n", "<br>")
        _mine = who.lower() == "vous"
        _color = "#8c8678" if _mine else "#0d7a5f"  # Prospect vert, Vous gris
        _bg = "#f4f1ea" if _mine else "#f3f9f6"
        _items.append(
            f'<div style="margin:0 0 8px;padding:8px 12px;background:{_bg};'
            f'border-left:3px solid {_color};border-radius:0 6px 6px 0;{_wrap}">'
            f'<div style="font-size:10px;text-transform:uppercase;letter-spacing:.04em;'
            f'color:{_color};font-weight:bold;margin-bottom:3px">{who}'
            + (f' &middot; {when}' if when else '') + '</div>'
            f'<div style="font-size:13.5px;color:#3a352c;line-height:1.5;{_wrap}">{txt}</div>'
            '</div>'
        )
    history_html = (
        '<div style="padding:14px 16px;background:#fff;border-bottom:1px solid #eee4d0">'
        '<div style="font-size:10px;text-transform:uppercase;letter-spacing:.06em;'
        'color:#a89066;font-weight:bold;margin-bottom:8px">La conversation</div>'
        + "".join(_items) + '</div>'
    )
    return (
        '<div style="max-width:600px;border:1px solid #e7ddc4;border-radius:10px;'
        f'overflow:hidden;font-family:Arial,Helvetica,sans-serif;{_wrap}">'
        '<table style="width:100%;table-layout:fixed;border-collapse:collapse;background:#faf5e9">'
        '<tr><td style="padding:12px 16px;font-size:11px;letter-spacing:.1em;'
        'text-transform:uppercase;color:#a07520;font-weight:bold">Prospect intéressé</td>'
        '<td style="padding:12px 16px;font-size:11px;letter-spacing:.1em;'
        'text-transform:uppercase;color:#c0ad82;text-align:right">Transfert automatique</td>'
        '</tr></table>'
        '<table style="width:100%;table-layout:fixed;border-collapse:collapse;background:#fff">'
        f'{rows}</table>'
        '<div style="padding:14px 16px;background:#faf5e9;font-size:13.5px;color:#4a4438;'
        f'border-bottom:1px solid #eee4d0;{_wrap}"><strong>À faire de votre côté :</strong> '
        'rappeler ou répondre sous 48 h ouvrées. Le prospect sait qui vous êtes et '
        'attend votre retour.</div>'
        + history_html +
        '</div>'
    )


# === MISES EN RELATION : archive + rapport par compte (Rudy 01/10) ============

def _handoff_record(alert_id: str, client_id: str, email: str,
                    alert: dict | None = None) -> dict:
    """Fiche d'une mise en relation, reconstruite depuis l'alerte au 1er clic.

    `alert` évite de relire le journal quand l'appelant a déjà l'alerte en main
    (rattrapage des transferts antérieurs à l'archivage)."""
    from datetime import datetime as _dt, timezone as _tz

    from src.classifier import readable_text as _rt

    a: dict = alert or {}
    if not a and alert_id:
        for src in (kvstore.recent_alerts(),
                    kvstore.recent_actions(kvstore.MAX_LOG_ENTRIES)):
            for e in (src or []):
                if f"{e.get('at', '')}|{(e.get('from') or '').lower()}" == alert_id:
                    a = e
                    break
            if a:
                break
    # L'id de l'alerte sert à récupérer la conversation (clé dédiée) ; on le
    # déduit de l'alerte quand l'appelant ne l'a pas (rattrapage).
    if not alert_id and a:
        alert_id = f"{a.get('at', '')}|{(a.get('from') or '').lower()}"
    hist = a.get("history") or []
    if not hist and alert_id and a.get("has_ctx"):
        hist = ((kvstore.get_alert_contexts([alert_id]) or {}).get(alert_id)
                or {}).get("history") or []
    detail = ", ".join(x for x in [
        str(a.get("industry") or ""),
        (f"{a.get('size')} salariés" if a.get("size") else ""),
        str(a.get("city") or ""),
    ] if x)
    who = str(a.get("job") or a.get("pname") or "Contact")
    coords = " - ".join(x for x in [
        (f"tél {a.get('prospect_phone')}" if a.get("prospect_phone") else ""), email,
    ] if x)
    return {
        "at": _dt.now(_tz.utc).isoformat(),       # date de la mise en relation
        "reply_at": str(a.get("at") or ""),       # date de la réponse du prospect
        "client_id": client_id,
        "email": email,
        "company": _rt(str(a.get("company") or "")),
        "detail": _rt(detail),
        "contact": _rt(who + (f" - {coords}" if coords else "")),
        "campaign": _rt(str(a.get("campaign_name") or a.get("campaign_id") or "")),
        # Entier aussi dans la fiche archivee du transfert (Rudy 10/11).
        "message": _rt(str(a.get("reply") or "")),
        "history": [{**h, "text": _rt(str(h.get("text") or ""))} for h in hist][:16],
        "intent": str(a.get("intent") or ""),
    }


def _month_label(iso: str) -> tuple[str, str]:
    """(clé triable « 2026-09 », libellé « Septembre 2026 ») depuis un ISO."""
    try:
        from datetime import datetime as _dt
        d = _dt.fromisoformat(str(iso).replace("Z", "+00:00"))
    except Exception:  # noqa: BLE001
        return "0000-00", "Date inconnue"
    return f"{d.year}-{d.month:02d}", f"{_MONTHS_FR[d.month - 1].capitalize()} {d.year}"


def _handoff_report_html(client: dict, records: list[dict]) -> str:
    """Compte rendu client : synthèse des leads puis les mises en relation,
    mois par mois, avec la fiche complète de chaque transfert."""
    e = html.escape
    name = e(str(client.get("name") or client.get("id") or ""))
    months: dict[str, list[dict]] = {}
    labels: dict[str, str] = {}
    for r in records:
        key, lbl = _month_label(r.get("at") or r.get("reply_at") or "")
        months.setdefault(key, []).append(r)
        labels[key] = lbl
    order = sorted(months, reverse=True)
    total = len(records)
    first_lbl = labels.get(order[-1], "—") if order else "—"
    last_lbl = labels.get(order[0], "—") if order else "—"
    avg = round(total / len(order), 1) if order else 0

    _wrap = "word-break:break-word;overflow-wrap:anywhere"
    _fam = "font-family:Arial,Helvetica,sans-serif"
    rows = "".join(
        f'<tr><td style="padding:6px 14px;border-bottom:1px solid #eee4d0;font-size:14px">'
        f'{e(labels[k])}</td>'
        f'<td style="padding:6px 14px;border-bottom:1px solid #eee4d0;font-size:14px;'
        f'text-align:right;font-weight:bold">{len(months[k])}</td></tr>'
        for k in order
    )
    synth = (
        f'<div style="{_fam};max-width:680px">'
        f'<div style="background:#faf5e9;border:1px solid #e7ddc4;border-radius:10px;'
        f'padding:16px 18px;margin-bottom:18px">'
        f'<div style="font-size:11px;letter-spacing:.1em;text-transform:uppercase;'
        f'color:#a07520;font-weight:bold;margin-bottom:6px">Compte rendu — {name}</div>'
        f'<div style="font-size:15px;color:#2b2823;line-height:1.6">'
        f'<b>{total} prospect(s) transmis</b> au total'
        + (f", de {e(first_lbl)} à {e(last_lbl)}" if order else "")
        + (f" — soit {avg} par mois en moyenne." if order else ".")
        + '</div>'
        + (f'<table style="border-collapse:collapse;margin-top:12px;min-width:260px">'
           f'{rows}</table>' if rows else "")
        + '</div>'
    )
    if not records:
        return (synth + '<div style="' + _fam + ';font-size:14px;color:#5c574c">'
                'Aucune mise en relation enregistrée pour ce compte.</div></div>')

    blocks = []
    for k in order:
        items = sorted(months[k], key=lambda r: str(r.get("at") or ""), reverse=True)
        blocks.append(
            f'<h3 style="{_fam};font-size:16px;color:#2b2823;margin:22px 0 10px;'
            f'padding-bottom:6px;border-bottom:2px solid #e7ddc4">{e(labels[k])}'
            f' <span style="color:#8c8678;font-weight:normal;font-size:13px">'
            f'— {len(items)} mise(s) en relation</span></h3>'
        )
        for r in items:
            when = _time_fr(r.get("at") or "")
            blocks.append(
                f'<div style="{_fam};font-size:12px;color:#8c8678;margin:0 0 4px;{_wrap}">'
                f'Transmis le {e(when)}</div>'
                + _handoff_email_html(
                    str(r.get("company") or ""), str(r.get("detail") or ""),
                    str(r.get("contact") or ""), str(r.get("campaign") or ""),
                    str(r.get("message") or ""), history=r.get("history") or [])
                + '<div style="height:14px"></div>'
            )
    return synth + "".join(blocks) + '</div>'


def _render(client_filter: str | None = None) -> str:
    # BUDGET DE TEMPS : Vercel coupe à 60s. Les enrichissements live ManyReach
    # (threads, noms de campagne, liens de challenge) peuvent cumuler trop de
    # latence sur cache froid → page blanche (504). On borne le temps passé sur
    # ces appels : au-delà du budget, on SAUTE les résolutions non-critiques et la
    # page s'affiche quand même (infos en cache/repli). Le cron suivant / render
    # suivant complétera (le cache se remplit progressivement).
    _t0 = _time.time()

    def _budget_left() -> float:
        return 45.0 - (_time.time() - _t0)

    enabled = kvstore.is_enabled()
    last_run = kvstore.get_last_run()
    last_run_fr = _time_fr(last_run) if last_run else "jamais"
    # Une seule lecture du log COMPLET (capé à MAX_LOG_ENTRIES côté KV). On
    # extrait alertes + envois + erreurs de TOUTE la fenêtre pour qu'une alerte
    # (lead chaud) ne disparaisse jamais juste à cause du volume — seule l'action
    # de Rudy (✕) la retire. Avant : alertes limitées aux 80 dernières actions →
    # un lead pouvait scroller hors vue en < 1 jour (cas jantes-alu-camping-car 16/06).
    actions_full_raw = kvstore.recent_actions(kvstore.MAX_LOG_ENTRIES)

    # FILTRE ANTI-CONTAMINATION : ce dashboard est dédié au bot ManyReach
    # uniquement. Si Rudy a un autre projet (LinkedIn / Prospect Perso) qui
    # partage le même Vercel KV, ses entrées peuvent atterrir dans le même
    # action_log → pollue cette vue. On exclut tout ce qui parle de LinkedIn /
    # cookies / autres signaux du LinkedIn bot. Filtre AVANT _compute_stats
    # pour que les KPIs ne soient pas non plus pollués.
    def _is_foreign_entry(a: dict) -> bool:
        blob = (
            str(a.get("status", ""))
            + " " + str(a.get("subject", ""))
            + " " + str(a.get("response", ""))
            + " " + str(a.get("intent", ""))
        ).lower()
        for token in ("linkedin", "cookies linkedin", "cookie linkedin", "cookies manquants", "prospect_perso", "prospect-perso"):
            if token in blob:
                return True
        return False

    actions_full = [a for a in actions_full_raw if not _is_foreign_entry(a)]
    actions = actions_full  # alertes/envois/erreurs extraits de la fenêtre complète
    perf = _perf_30d(actions_full)
    ov = kvstore.get_settings_overrides()
    sending = ov.get("sending", {})
    hours = sending.get("allowed_hours", [9, 19])
    min_age = sending.get("min_reply_age_minutes", 12)

    # Tri 3 catégories : alertes Rudy (priorité), envois auto, erreurs, silencieux
    alerts = []        # à traiter par Rudy (leads chauds, RDV, plus tard, redirect)
    sent_list = []     # envois auto du bot
    error_list = []    # ❌ erreurs
    silent_list = []   # silencieux + ack + autre
    challenge_list = []  # 🛡 challenges antispam (MailInBlack & co) à valider
    dismissed = kvstore.get_dismissed_alerts()  # alertes que Rudy a déjà traitées

    # Multi-clients : liste des comptes + assignations manuelles (triage).
    clients_all = kvstore.get_clients()
    if not clients_all:
        # Bootstrap serveur : crée le compte par défaut "MOI" (Rudy) pré-rempli.
        # S'exécute côté Vercel (le KV y est accessible, contrairement au local).
        # One-shot : dès qu'un client existe, on ne re-seed plus.
        try:
            kvstore.set_clients([DEFAULT_CLIENT_SEED])
            clients_all = [DEFAULT_CLIENT_SEED]
        except Exception:  # noqa: BLE001
            pass
    # ESPACES : un compte par workspace ManyReach configuré (variable
    # MANYREACH_API_KEY_<ID>). Créé automatiquement s'il manque — avant, il
    # fallait le créer à la main avec exactement le bon id (Rudy 29/09, Laeris).
    try:
        from src.clients import ensure_space_clients
        from src.manyreach import workspace_api_keys
        clients_all, _new_clients = ensure_space_clients(
            clients_all, workspace_api_keys().keys())
        if _new_clients:
            kvstore.set_clients(clients_all)
    except Exception:  # noqa: BLE001
        pass
    clients_by_id = {c.get("id"): c for c in clients_all if c.get("id")}
    triage_map = kvstore.get_triage()  # {alert_id: client_id}
    camp_names: dict[str, str] = {}  # {campaign_id: nom} pour l'email de transfert

    # Compte par défaut (is_default) = FOURRE-TOUT : toute réponse non rattachée
    # explicitement à un autre client lui revient. Indispensable pour l'historique
    # (entrées loguées avant l'existence des comptes → pas de client_id).
    _default_cid = None
    for _c in clients_all:
        if _c.get("is_default"):
            _default_cid = _c.get("id")
            break
    if _default_cid is None and clients_all:
        _default_cid = clients_all[0].get("id")

    # SWITCHER DE COMPTE : filtre la vue (alertes/envois/perf) sur un client.
    # None = tous les comptes. Client effectif = triage → client_id stocké →
    # sinon le compte par défaut (fourre-tout).
    def _eff_client_id(a: dict) -> str | None:
        aid = f"{a.get('at', '')}|{(a.get('from') or '').lower()}"
        return triage_map.get(aid) or a.get("client_id") or _default_cid

    sel_client = client_filter if (client_filter and client_filter in clients_by_id) else None
    if sel_client:
        perf = _perf_30d([a for a in actions_full if _eff_client_id(a) == sel_client])

    # TOUTES LES ALERTES (Rudy 16/09) : plus d'auto-résolution. Le journal
    # principal ne garde que MAX_LOG_ENTRIES actions (envois, silencieux…) →
    # les alertes plus anciennes en sortaient. Elles sont aussi copiées dans une
    # liste KV dédiée (kvstore.recent_alerts) qu'on relit ici en complément.
    _alert_ids_seen: set[str] = set()
    _log_ids = {f"{a.get('at', '')}|{(a.get('from') or '').lower()}" for a in actions}
    # SANTÉ DE LA LECTURE (Rudy 19/10). Une alerte écrite mais jamais affichée
    # est invisible des deux côtés : rien dans le dashboard, rien dans les logs.
    # On mesure donc l'écart entre ce que le KV CONTIENT et ce qu'on arrive à
    # relire, et on l'affiche sous les alertes. Cas agnes.coppo : le bot avait
    # écrit l'alerte (KVprocessed=OUI, statut Neutral, tag bot:lukewarm) et
    # l'espace Laeris affichait pourtant 0.
    _alert_stats: dict = {}
    _raw_alerts = kvstore.recent_alerts(stats=_alert_stats) or []
    _alert_stats["masquees"] = sum(
        1 for a in _raw_alerts
        if f"{a.get('at', '')}|{(a.get('from') or '').lower()}" in dismissed
    )
    _alert_stats["etrangeres"] = sum(1 for a in _raw_alerts if _is_foreign_entry(a))
    _extra_alerts = [
        a for a in _raw_alerts
        if not _is_foreign_entry(a)
        and f"{a.get('at', '')}|{(a.get('from') or '').lower()}" not in _log_ids
    ]

    # Seuils d'ancienneté des ERREURS masquées automatiquement :
    #  - erreur générique non résolue > 3 jours = bruit → cachée.
    #  - erreur TRANSITOIRE (timeout / connexion) > 4h → cachée : le bot réessaie
    #    tout seul au cron suivant, donc un timeout ponctuel se répare seul. Une
    #    erreur de timeout PERSISTANTE re-logge à chaque cron (timestamp frais) →
    #    reste visible. Évite que 1-2 timeouts réseau traînent des jours.
    try:
        from datetime import datetime as _dt2, timedelta as _td2, timezone as _tz2
        _now2 = _dt2.now(_tz2.utc)
        _err_stale_cutoff = (_now2 - _td2(days=3)).isoformat()
        _err_transient_cutoff = (_now2 - _td2(hours=4)).isoformat()
    except Exception:  # noqa: BLE001
        _err_stale_cutoff = _err_transient_cutoff = ""

    # TEXTE LISIBLE (Rudy 16/09) : les entrées déjà enregistrées gardent parfois
    # des entités HTML brutes (&eacute;…) et la citation du cold mail (« a
    # &eacute;crit : » n'était pas reconnu). On décode et on recoupe à l'affichage.
    from src.classifier import _trim_quoted_history as _tq_disp, readable_text

    def _readable(txt: str) -> str:
        return _tq_disp(re.sub(r"\s+", " ", readable_text(txt)).strip())

    # Les alertes de la liste dédiée passent APRÈS le journal : l'ordre reste du
    # plus récent au plus ancien (elles sont toutes antérieures au journal).
    for a in actions + _extra_alerts:
        if a.get("reply"):
            a["reply"] = _readable(str(a["reply"]))
        if a.get("subject"):
            a["subject"] = readable_text(str(a["subject"]))
        intent = a.get("intent", "")
        status = a.get("status", "")
        alert_id = f"{a.get('at', '')}|{(a.get('from') or '').lower()}"
        if intent == "error" or "ERREUR" in status:
            # AUTO-RÉSOLUTION : si une autre entrée plus récente concerne le
            # même email (envoi auto, alerte, silent), c'est que le bot a retry
            # avec succès au cron suivant → on cache l'erreur. Sinon Rudy doit
            # la voir (ou la dismiss manuellement avec ✕).
            err_email = (a.get("from") or "").lower().strip()
            err_at = a.get("at", "")
            resolved = err_email and any(
                (o.get("from") or "").lower().strip() == err_email
                and o.get("at", "") > err_at
                and o.get("intent") != "error"
                and "ERREUR" not in str(o.get("status", ""))
                for o in actions
            )
            # Timeout / erreur de connexion = transitoire (le bot réessaie) → seuil
            # court (4h). Autres erreurs → seuil 3 jours.
            _st_low = str(status).lower()
            _transient = ("timed out" in _st_low or "timeout" in _st_low
                          or "connection error" in _st_low or "connection aborted" in _st_low)
            # TIMEOUT D'ENVOI (réponse manuelle / clôture IA) : désormais géré
            # proprement (l'envoi part souvent quand même, et le LEAD reste
            # visible en alerte s'il n'est pas parti). Ces vieilles entrées
            # d'erreur sont du bruit → on les masque rétroactivement, sans
            # attendre le seuil de 4h. Le prospect reste actionnable via son alerte.
            _send_timeout = _transient and ("échou" in _st_low or "echou" in _st_low)
            _cutoff = _err_transient_cutoff if _transient else _err_stale_cutoff
            too_old = bool(_cutoff and err_at and err_at < _cutoff)
            if not resolved and not too_old and not _send_timeout and alert_id not in dismissed:
                error_list.append(a)
        elif (intent == "wrong_person_redirect"
              and "envoyé" not in status and "ALERTE" not in status):
            # Jamais d'alerte pour ces cas → cachés rétroactivement (entries
            # loggées avant). Depuis le 15/09, une vraie personne « pas nous »
            # reçoit la réponse type : ces envois tombent dans sent_list plus bas.
            silent_list.append(a)
        elif intent in ALERT_INTENTS or "ALERTE" in status:
            # TOUTES LES ALERTES (Rudy 16/09) : plus aucun masquage automatique
            # (anciens filtres « répondu depuis », « texte de refus », « absence »,
            # « corps vide » retirés — ils cachaient de vraies pistes). Seule la
            # croix ✕ (ou une action du dashboard qui la déclenche) retire une alerte.
            if alert_id not in dismissed and alert_id not in _alert_ids_seen:
                _alert_ids_seen.add(alert_id)
                alerts.append(a)
        elif intent == "mailinblack_pending":
            # Challenge antispam (MailInBlack & co) → section dédiée en bas de
            # page, avec le lien de validation direct quand on l'a. ✕ = traité.
            if alert_id not in dismissed:
                challenge_list.append(a)
        elif "envoyé" in status:
            sent_list.append(a)
        elif intent in ("run_now", "diagnose", "manual_reply", "monthly_report",
                         "handoff", "test_resend", "retry_alerts", "recover_report"):
            # actions manuelles / diagnostics (+ vieux intents Resend obsolètes
            # encore présents dans le log) → ne pas polluer les compteurs
            pass
        elif intent != "bounce_or_auto":
            silent_list.append(a)

    # ENRICHISSEMENT LIVE DES ALERTES via ManyReach (mis en cache KV 30 min).
    # Pour chaque alerte affichée on récupère, depuis la SOURCE DE VÉRITÉ ManyReach
    # (sans plus jamais masquer l'alerte, cf. 16/09) :
    #  - la campagne D'ORIGINE + le mailbox expéditeur d'origine (1er Sent du thread)
    #    quand le reply n'a pas de campaign_id → permet un VRAI lien ManyReach vers
    #    la conversation de départ (et non un mailto), même pour les alertes créées
    #    avant qu'on stocke ces infos. Cas auberge-grand-maison/aemn/jeanmarc.houel.
    # Fail-open : si l'appel échoue, on garde l'alerte et le lien actuel.
    if alerts:
        def _ck(em: str) -> str:
            # v5 (16/09) : historique récupéré avec la clé de l'ESPACE du prospect
            # + textes décodés → invalide les caches v4 (vides pour Cmaclim).
            return "mrenrich:v6:" + em

        # 1) Charge le cache pour chaque email ; collecte les emails à interroger
        #    en live (cache froid). Dédup par email (plusieurs alertes même prospect).
        enrich: dict[str, dict | None] = {}
        # email -> (a-t-il déjà une campagne, compte client effectif)
        to_fetch: dict[str, tuple[bool, str]] = {}
        for a in alerts:
            em = (a.get("prospect_email") or a.get("from") or "").lower().strip()
            if not em or em in enrich or em in to_fetch:
                continue
            # Alerte récente : le bot y a déjà figé historique + fiche (16/09) →
            # pas d'appel live. Le budget va aux anciennes alertes qui en manquent.
            if a.get("history") or a.get("has_ctx"):
                continue
            _raw = kvstore.cache_get(_ck(em))
            if _raw:
                try:
                    enrich[em] = json.loads(_raw)
                except (json.JSONDecodeError, TypeError):
                    enrich[em] = None
            else:
                to_fetch[em] = (bool(a.get("campaign_id") or a.get("campaignId")),
                                str(_eff_client_id(a) or ""))

        # 2) Interroge ManyReach EN PARALLÈLE (httpx.Client est thread-safe). Évite
        #    le N×latence séquentiel sur cache froid. Fail-open par email.
        # Plafond dur : au plus 18 enrichissements live par render (le reste garde
        # ses valeurs stockées) → borne la latence, le cache se remplit au fil des
        # renders. Les non-cachés restants seront traités au prochain affichage.
        if len(to_fetch) > 14:
            to_fetch = dict(list(to_fetch.items())[:14])
        _client = None
        # GATE BUDGET : chaque enrichissement = 2 appels ManyReach (find_prospect +
        # get_prospect_thread). Si le render a déjà consommé son temps (ou que l'API
        # est saturée / rate-limitée), on SAUTE l'enrichissement plutôt que de risquer
        # un timeout Vercel (504). Les alertes gardent leurs valeurs stockées ; le
        # prochain render (API dégagée) enrichira. Évite la page morte (incident 20/08).
        # ESPACES (16/09) : la clé du compte principal ne voit pas les workspaces
        # → pour un prospect Cmaclim, ni fiche ni historique (l'email de transfert
        # ne montrait que le dernier message). Un client ManyReach PAR ESPACE.
        _space_clients: dict = {}
        if to_fetch and _budget_left() > 15:
            try:
                from src.manyreach import ManyReachClient, workspace_api_keys
                _client = ManyReachClient(timeout=6.0)
                _wkeys = workspace_api_keys()
                for _has, _cid in to_fetch.values():
                    if _cid in _wkeys and _cid not in _space_clients:
                        _space_clients[_cid] = ManyReachClient(
                            api_key=_wkeys[_cid], timeout=6.0)
            except Exception:  # noqa: BLE001
                _client = None  # fail-open : pas d'enrichissement (ex. clé absente)
        if _client is not None:
            from concurrent.futures import ThreadPoolExecutor

            def _fetch(item):
                em, (has_camp, _cid) = item
                _mr = _space_clients.get(_cid) or _client
                data: dict = {}
                try:
                    p = _mr.find_prospect_by_email(em)
                    if p:
                        data["status"] = p.sending_status or ""
                        data["prospect_email"] = p.email or em
                        # Données SOCIÉTÉ/CONTACT pour le transfert "Mettre en
                        # relation" (société, secteur, taille, ville, rôle, tél).
                        _raw = p.raw or {}
                        data["company"] = p.company or ""
                        data["industry"] = p.industry or ""
                        data["job"] = p.job_position or ""
                        data["website"] = p.website or ""
                        data["city"] = str(_raw.get("city") or "")
                        data["size"] = str(_raw.get("companySize") or "")
                        data["phone_live"] = str(_raw.get("phone") or "")
                        data["pname"] = " ".join(
                            x for x in [str(p.first_name or ""), str(p.last_name or "")]
                            if x and not x[:4].isdigit()
                        ).strip()
                        # On récupère le thread pour TOUTES les alertes (classiques
                        # incluses) : il sert au SUPERSEDE — si on a répondu APRÈS le
                        # reply qui a déclenché l'alerte (bot OU Rudy à la main dans
                        # ManyReach), l'alerte est traitée et doit disparaître. Sans ça
                        # une conversation déjà répondue reste en alerte avec un lien
                        # ManyReach qui ouvre vide (cas veterinairephoenix06).
                        thr = sorted(
                            _mr.get_prospect_thread(p.prospect_id),
                            key=lambda m: m.created_at,
                        )
                        # "On a parlé en dernier" = dernier message du thread est un
                        # Sent/SentManual de notre côté → date ISO du dernier message.
                        # Comparée à l'heure de l'alerte en étape 3 pour masquer.
                        if thr and thr[-1].type in ("Sent", "SentManual"):
                            data["we_spoke_last_at"] = thr[-1].created_at.isoformat()
                        # HISTORIQUE COMPLET des échanges (pour l'email de transfert).
                        # ManyReach renvoie chaque envoi du bot 2x (Sent + SentManual,
                        # même msgId) → on dédoublonne par msgId.
                        # Même construction que le bot (src/conversation) : dans un
                        # espace, nos emails sont reconstitués depuis les citations.
                        try:
                            from src.conversation import build_history
                            data["history"] = build_history(thr)
                        except Exception:  # noqa: BLE001
                            pass
                        # Champs in-app (réponse via API) : UNIQUEMENT pour les
                        # orphelins (hors campagne) — les classiques gardent le lien.
                        if not has_camp:
                            for m in thr:
                                if m.type in ("Sent", "SentManual") and m.campaign_id:
                                    data["campaign"] = str(m.campaign_id)
                                    data["sender"] = m.from_email or ""
                                    break
                            for m in reversed(thr):
                                if m.type == "Reply":
                                    data["reply_msgid"] = m.message_id
                                    # Message COMPLET du prospect → nécessaire pour
                                    # répondre à un orphelin depuis le dashboard
                                    # (le champ KV stocké est tronqué).
                                    try:
                                        from src.classifier import _strip_html, _trim_quoted_history
                                        data["reply_full"] = _trim_quoted_history(
                                            _strip_html(m.body or "")
                                        )[:4000]
                                    except Exception:  # noqa: BLE001
                                        pass
                                    break
                    kvstore.cache_set(_ck(em), json.dumps(data), 6 * 3600)  # 6 h (16/09)
                    return em, data
                except Exception:  # noqa: BLE001
                    return em, None  # fail-open, ne pas cacher l'échec

            # BORNE DURE dans le temps. ⚠️ On N'utilise PAS `with ...:` car la sortie
            # du context manager fait shutdown(wait=True) = attend TOUS les threads
            # (même les traînards) → ce qui recréerait le 504. On gère l'exécuteur à
            # la main et on shutdown(wait=False) : les appels non finis (API lente/
            # saturée/429) sont ABANDONNÉS, le render rend la main tout de suite.
            import concurrent.futures as _cf
            _ex = ThreadPoolExecutor(max_workers=8)
            try:
                _deadline = max(4.0, min(_budget_left() - 8.0, 28.0))
                _futs = {_ex.submit(_fetch, it): it[0]
                         for it in list(to_fetch.items())}
                _done, _pending = _cf.wait(_futs, timeout=_deadline)
                for f in _done:
                    try:
                        em, data = f.result()
                        enrich[em] = data
                    except Exception:  # noqa: BLE001
                        pass
            finally:
                try:
                    _ex.shutdown(wait=False, cancel_futures=True)
                except TypeError:  # py<3.9 : pas de cancel_futures
                    _ex.shutdown(wait=False)
                for _c in [_client, *_space_clients.values()]:
                    try:
                        _c.close()
                    except Exception:  # noqa: BLE001
                        pass

        # 3) Applique : masque les prospects TERMINAUX, injecte les champs d'enrichi.
        #    ⚠️ On N'injecte PAS data["campaign"] dans campaign_id : un reply orphelin
        #    n'est dans aucune campagne côté ManyReach → URL inbox scopée campagne
        #    vide. La campagne d'origine reste une INFO (badge), le lien reste mailto.
        _kept = []
        for a in alerts:
            em = (a.get("prospect_email") or a.get("from") or "").lower().strip()
            data = enrich.get(em)
            if data:
                # (16/09) On NE masque plus les alertes d'un prospect terminal ou
                # auquel on a répondu depuis : toutes les alertes restent visibles
                # jusqu'à la croix ✕. L'enrichissement sert seulement à compléter.
                if data.get("prospect_email") and not a.get("prospect_email"):
                    a["prospect_email"] = data["prospect_email"]
                if data.get("campaign") and not a.get("origin_campaign_id"):
                    a["origin_campaign_id"] = data["campaign"]
                if data.get("sender"):
                    a["_sender_mailbox"] = data["sender"]
                if data.get("reply_msgid") and not a.get("message_id"):
                    a["message_id"] = data["reply_msgid"]
                # Message complet (orphelin) → remplace le reply STOCKÉ seulement si
                # le corps live est RÉELLEMENT meilleur (non vide, pas "[No Body
                # Detail]", et plus long que le stocké). ManyReach renvoie souvent un
                # corps vide via le thread alors que le stocké a le vrai texte capté
                # à l'ingestion → ne jamais l'écraser par du vide (cas ruben@lasolas).
                # Toujours décodé/recoupé : un cache peut contenir des entités HTML.
                _rf = _readable(str(data.get("reply_full") or ""))
                if (_rf and "no body detail" not in _rf.lower()
                        and len(_rf) > len(str(a.get("reply") or "").strip())):
                    a["reply"] = _rf
                # Données société/contact pour le transfert "Mettre en relation".
                for _k in ("company", "industry", "job", "website", "city",
                           "size", "phone_live", "pname"):
                    if data.get(_k) and not a.get("_" + _k):
                        a["_" + _k] = data[_k]
                if data.get("history") and not a.get("_history"):
                    a["_history"] = [
                        {**h, "text": _readable(str(h.get("text") or ""))}
                        for h in data["history"]
                    ]
            _kept.append(a)
        alerts = _kept

    # HISTORIQUE des alertes : stocké dans une clé par alerte (les entrées de
    # journal doivent rester légères). Un seul MGET pour toutes celles affichées.
    _need_ctx = [
        f"{a.get('at', '')}|{(a.get('from') or '').lower()}"
        for a in alerts if a.get("has_ctx") and not a.get("history")
    ]
    if _need_ctx:
        _ctxs = kvstore.get_alert_contexts(_need_ctx[:120]) or {}
        for a in alerts:
            _ck_a = f"{a.get('at', '')}|{(a.get('from') or '').lower()}"
            _hist = (_ctxs.get(_ck_a) or {}).get("history")
            if _hist:
                a["history"] = _hist

    keyq = os.environ.get("DASHBOARD_KEY")
    keyparam = f"?key={keyq}" if keyq else ""

    # Dernier diagnostic prospect → bannière dans la zone Actions
    last_diag = None
    for a in actions_full:
        if a.get("intent") == "diagnose":
            last_diag = a
            break
    diag_banner = ""
    if last_diag:
        when = _time_fr(last_diag.get("at", ""))
        st = str(last_diag.get("response") or last_diag.get("status", ""))
        diag_banner = (
            f'<div class="diag-banner">📋 {html.escape(when)} — {html.escape(st)}</div>'
        )

    # Dernier reporting mensuel généré → bloc copiable (préfère le compte affiché).
    report_entry = None
    for a in actions_full:
        _rid = f"{a.get('at', '')}|{(a.get('from') or '').lower()}"
        if (a.get("intent") in ("monthly_report", "handoff_report", "recover_report")
                and _rid not in dismissed   # fermé par Rudy → on ne l'affiche plus
                and (not sel_client or a.get("client_id") == sel_client)):
            report_entry = a
            break
    report_card = ""
    if report_entry:
        _resp = str(report_entry.get("response") or "")
        if report_entry.get("intent") == "handoff_report" and not _resp.strip():
            _hcid = str(report_entry.get("client_id") or "")
            try:
                _hrecs = [x for x in (kvstore.handoff_records() or [])
                          if str(x.get("client_id") or "") == _hcid]
                _hrecs.sort(key=lambda x: str(x.get("at") or ""), reverse=True)
                _resp = _handoff_report_html(
                    clients_by_id.get(_hcid) or {"id": _hcid, "name": _hcid}, _hrecs)
            except Exception as _he:  # noqa: BLE001
                _resp = ("Le rapport n'a pas pu être affiché ici "
                         f"({str(_he)[:120]}). Le bouton « Télécharger le PDF » reste utilisable.")
        # Nouveau format = HTML (commence par "<div"). Ancien = texte simple → on
        # l'échappe dans un <pre> pour ne pas casser l'affichage.
        if _resp.lstrip().startswith("<"):
            _rbody = _resp
        else:
            _rbody = f'<pre style="white-space:pre-wrap;font-family:inherit;margin:0">{html.escape(_resp)}</pre>'
        _rwhen = html.escape(_time_fr(report_entry.get("at", "")))
        _rname = html.escape(str(report_entry.get("subject") or "Reporting mensuel").replace("📊 ", ""))
        _rid = html.escape(f"{report_entry.get('at', '')}|{(report_entry.get('from') or '').lower()}")
        # Bouton ✕ pour FERMER le reporting une fois copié/envoyé (sinon il reste
        # affiché en permanence). Réutilise dismiss_alert (masque via KV).
        _close_report = (
            f'<form method="POST" action="/{keyparam}" style="display:inline;margin-left:auto" '
            f'onsubmit="this.querySelector(\'button\').disabled=true;return true;">'
            f'<input type="hidden" name="action" value="dismiss_alert">'
            f'<input type="hidden" name="alert_id" value="{_rid}">'
            f'<button type="submit" class="alert-dismiss" title="Fermer le reporting (le cacher)">✕</button>'
            f'</form>'
        )
        # Copie RICHE : on sélectionne le bloc rendu et on copie → coller dans
        # Gmail conserve la mise en forme (titres, couleurs, tableau).
        _copy_js = (
            "var el=document.getElementById('reportHtml');"
            "var r=document.createRange();r.selectNodeContents(el);"
            "var s=window.getSelection();s.removeAllRanges();s.addRange(r);"
            "try{document.execCommand('copy');}catch(e){}"
            "s.removeAllRanges();this.textContent='\\u2713 Copié (mise en forme conservée) !';"
        )
        # Conseils POUR RUDY — affichés dans le dashboard mais HORS du bloc
        # #reportHtml → jamais copiés dans l'email envoyé au client.
        _tips = report_entry.get("tips") or []
        _tips_block = ""
        if _tips:
            _lis = "".join(
                f'<li style="margin:5px 0">{html.escape(str(t))}</li>' for t in _tips
            )
            _tips_block = (
                '<div class="report-tips">'
                '<div class="report-tips-h">💡 Conseils pour améliorer '
                '<span class="report-tips-tag">pour toi — NON envoyé au client</span></div>'
                f'<ul class="report-tips-ul">{_lis}</ul>'
                '</div>'
            )
        # PDF : on ouvre le rapport seul dans un onglet et on lance l'impression
        # → « Enregistrer au format PDF » du navigateur. Pas de dépendance
        # serveur, et la mise en forme du rapport est conservée telle quelle.
        _pdf_css = (
            "@page{margin:14mm}"
            "body{margin:0;font-family:Arial,Helvetica,sans-serif;"
            "-webkit-print-color-adjust:exact;print-color-adjust:exact}"
            "h3{page-break-after:avoid}div{page-break-inside:avoid}"
        )
        _pdf_js = (
            "var w=window.open('','_blank');if(!w){return;}"
            "w.document.write('<!doctype html><html><head><meta charset=utf-8>"
            f"<title>{_rname}</title><style>{_pdf_css}</style></head><body>'"
            "+document.getElementById('reportHtml').innerHTML+'</body></html>');"
            "w.document.close();w.focus();setTimeout(function(){w.print();},400);"
        )
        _is_handoff = report_entry.get("intent") == "handoff_report"
        _is_recover = report_entry.get("intent") == "recover_report"
        _icon = "🔎" if _is_recover else ("🤝" if _is_handoff else "📊")
        _hint = ("Résultat du rattrapage, compte par compte."
                 if _is_recover else
                 "Colle-le dans un email à ton client, ou imprime-le en PDF."
                 if _is_handoff else
                 "Colle-le dans un email à ton client (Gmail garde la mise en "
                 "forme). Tu peux ajuster avant d'envoyer.")
        report_card = (
            '<div class="card report-card">'
            f'<h2>{_icon} {_rname} <span class="report-when">généré {_rwhen}</span>{_close_report}</h2>'
            f'<div id="reportHtml" class="report-render">{_rbody}</div>'
            '<div class="report-actions">'
            f'<button type="button" class="{"btn-outline" if _is_handoff else "btn-primary"}" onclick="{_copy_js}">📋 Copier le rapport</button>'
            + (
                # VRAI FICHIER (Rudy 01/12 : « ne permet pas de download le pdf »).
                # L'ancien bouton ouvrait la fenêtre d'impression : rien ne se
                # téléchargeait, et un bloqueur de fenêtres le rendait muet.
                f'<a class="btn-primary btn-lien" download '
                f'href="/{keyparam}{"&" if keyparam else "?"}rapport_pdf='
                f'{urllib.parse.quote(str(report_entry.get("client_id") or ""))}" '
                f'title="Télécharge le rapport complet en fichier PDF">⬇ Télécharger le PDF</a>'
                if _is_handoff and report_entry.get("client_id") else ""
            )
            + f'<button type="button" class="btn-outline" onclick="{_pdf_js}" '
            f'title="Ouvre la fenêtre d\'impression du navigateur">🖨 Imprimer</button>'
            f'<span class="report-hint">{_hint}</span>'
            '</div>'
            f'{_tips_block}'
            '</div>'
        )

    # Options du sélecteur de compte pour le bouton "Reporting mensuel".
    _report_opts = "".join(
        f'<option value="{html.escape(str(c.get("id")))}"'
        f'{" selected" if sel_client == c.get("id") else ""}>'
        f'{html.escape(str(c.get("name") or c.get("id")))}</option>'
        for c in clients_all if c.get("id")
    )

    # Couleur statut bot
    status_color = "#2e7d52" if enabled else "#d4493f"
    status_txt = "EN MARCHE" if enabled else "EN PAUSE"
    status_pill_cls = "on" if enabled else "off"
    toggle_label = "Mettre en pause" if enabled else "Réactiver le bot"
    toggle_val = "0" if enabled else "1"

    # Calcul "fraîcheur" du dernier passage
    last_run_freshness = ""
    if last_run:
        try:
            from datetime import datetime as _dt, timezone as _tz
            lr = _dt.fromisoformat(last_run)
            mins = int((_dt.now(_tz.utc) - lr).total_seconds() / 60)
            if mins < 10:
                last_run_freshness = f'<span class="fresh-ok">à jour ({mins} min)</span>'
            elif mins < 30:
                last_run_freshness = f'<span class="fresh-warn">il y a {mins} min</span>'
            else:
                last_run_freshness = f'<span class="fresh-ko">⚠️ il y a {mins} min — le cron ne tourne peut-être plus</span>'
        except Exception:
            pass

    # ESPACES : l'Unibox ManyReach est scopée par compte via le paramètre `o=`.
    # Avec l'id de l'organisation principale, un prospect d'espace ouvrait
    # l'Unibox par défaut, vide (Rudy 02/10). On résout l'id de chaque espace
    # avec SA clé (account_context), mis en cache KV 7 j.
    _mr_org_default = os.environ.get("MANYREACH_ORG_ID", "7288")
    _space_org: dict[str, str] = {}
    try:
        from src.manyreach import ManyReachClient as _MRC3
        from src.manyreach import workspace_api_keys as _wak3
        for _cid3, _key3 in (_wak3() or {}).items():
            # Override manuel possible : MANYREACH_ORG_ID_<ID> (ex. _CMACLIM),
            # utile si l'API ne renvoie pas le contexte de la clé.
            _env_oid = os.environ.get(
                "MANYREACH_ORG_ID_" + _cid3.upper().replace("-", "_"), "").strip()
            if _env_oid:
                _space_org[_cid3] = _env_oid
                continue
            _hit = kvstore.cache_get(f"mrorg:v1:{_cid3}")
            if _hit:
                if _hit != "-":
                    _space_org[_cid3] = str(_hit)
                continue
            if _budget_left() < 10:
                continue  # cache froid + render serré → org par défaut ce coup-ci
            _oid = ""
            try:
                _c3 = _MRC3(api_key=_key3, timeout=6.0)
                try:
                    _oid = str((_c3.account_context() or {}).get("id") or "")
                finally:
                    _c3.close()
            except Exception:  # noqa: BLE001
                _oid = ""
            kvstore.cache_set(f"mrorg:v1:{_cid3}", _oid or "-", 7 * 24 * 3600)
            if _oid:
                _space_org[_cid3] = _oid
    except Exception:  # noqa: BLE001
        pass

    def _mr_org_for(a: dict) -> str:
        """Id d'organisation ManyReach pour les liens de CETTE entrée."""
        return _space_org.get(str(_eff_client_id(a) or ""), _mr_org_default)

    # MAQUETTES (Rudy 30/11) : bouton « Envoyer maquette » sur les alertes du
    # compte principal seulement (les espaces clients ne vendent pas de site).
    try:
        from src.manyreach import workspace_api_keys as _wak_m
        _ws_ids = set((_wak_m() or {}).keys())
    except Exception:  # noqa: BLE001
        _ws_ids = set()
    try:
        from src import maquettes as _maqm
        _maq_fiches = _maqm.toutes() if kvstore.kv_available() else []
    except Exception:  # noqa: BLE001
        _maq_fiches = []
    _maq_par_email = {str(f.get("email") or "").lower(): f for f in _maq_fiches
                      if isinstance(f, dict)}

    def _alert_row(a: dict) -> str:
        intent = a.get("intent", "")
        intent_label, intent_color = _INTENT_FR.get(intent, (intent, "#8a8579"))
        # DATE DU PROSPECT, PAS LA NÔTRE (Rudy 16/11). `at` est l'heure de
        # TRAITEMENT par le bot. Une réponse de Françoise Curzi du 2 novembre
        # s'affichait « 16/11 01:25 » — elle avait attendu quatorze jours, et
        # l'écran disait le contraire. On affiche l'arrivée du message, et le
        # délai dès qu'il dépasse une journée : c'est l'information qui compte.
        when = _time_fr(a.get("reply_at") or a.get("at", ""))
        _retard = ""
        try:
            _ra, _pa = a.get("reply_at"), a.get("at")
            if _ra and _pa:
                _d = (datetime.fromisoformat(_pa) - datetime.fromisoformat(_ra)).days
                if _d >= 1:
                    _retard = (
                        f'<span class="alert-when" style="color:#b45309" '
                        f'title="Reçue le {html.escape(_time_fr(_ra))}, traitée '
                        f'seulement le {html.escape(_time_fr(_pa))}">'
                        f'⏳ remontée {_d} j plus tard</span>'
                    )
        except Exception:  # noqa: BLE001
            _retard = ""
        # RÉPONSE ILLISIBLE (texte non transmis par l'API ManyReach) : on la garde
        # DANS les alertes (jamais la planquer → sinon on rate des leads chauds),
        # mais on la marque clairement pour que Rudy sache qu'il faut l'ouvrir dans
        # l'outil pour lire le vrai message. On NORMALISE aussi le texte affiché à
        # l'affichage (pas seulement pour les nouvelles alertes) → les anciennes
        # entrées KV avec l'ancien libellé montrent quand même le bon texte.
        if "illisible via l'api" in str(a.get("reply") or "").lower():
            intent_label, intent_color = "📭 À lire dans l'outil", "#0d9488"
            a = {**a, "reply": "(message reçu mais illisible via l'API - ouvre la "
                               "conversation pour le lire et répondre)"}
        # E-MAIL ARRIVÉ HORS MANYREACH (Rudy 18/12) : déposé par le PC qui lit les
        # boîtes d'envoi (src/non_captes.py). L'étiquette le dit, sinon Rudy le
        # chercherait dans ManyReach, où il n'existe pas. Une demande RGPD garde
        # la sienne.
        if a.get("hors_manyreach") and intent != "legal_request":
            intent_label, intent_color = "📥 Reçu hors ManyReach", "#7c3aed"
        frm = html.escape(str(a.get("from", "")))
        # Message COMPLET (plus de troncature à 300) — nécessaire pour répondre,
        # surtout aux orphelins traités depuis le dashboard.
        reply_txt = html.escape(str(a.get("reply", "")))[:4000]
        raw_alert_id = f"{a.get('at', '')}|{(a.get('from') or '').lower()}"
        alert_id = html.escape(raw_alert_id)
        # Lien direct vers l'Unibox ManyReach filtré sur cette conversation.
        # IMPORTANT : on laisse activestatus= VIDE (au lieu de '1') pour que
        # les prospects passés en NotInterested (cas typique des "↪️ Mauvaise
        # personne" où le bot a déjà mis à jour le statut) restent visibles.
        # search=from:{email} reproduit ce que Rudy tape dans la barre d'inbox.
        # Si on a aussi un campaign_id (cas du reply lié à une campagne mais
        # prospect non retrouvé directement), on l'ajoute pour narrower la vue.
        mr_org = _mr_org_for(a)   # espace du prospect (sinon Unibox par défaut)
        reply_from = str(a.get("from", ""))
        # Email INITIAL du prospect (celui que ManyReach connaît / à qui réécrire).
        # 'from' = l'adresse qui A RÉPONDU, parfois orpheline (boîte perso, alias
        # Orange/wanadoo…). On cherche la conversation par l'email initial.
        prospect_email = str(a.get("prospect_email") or "").strip() or reply_from
        mr_email = urllib.parse.quote(prospect_email)
        # mr_camp = campagne DU REPLY (présente = classique). Si le reply EST dans
        # une campagne, le lien inbox scopé campagne ouvre bien la conversation
        # (validé Rudy). Si le reply est ORPHELIN (campaign_id absent), sa
        # conversation n'est dans aucune campagne côté ManyReach → toute URL inbox
        # scopée campagne reste VIDE → on passe au mailto. La campagne d'ORIGINE
        # (origin_campaign_id) n'est gardée que comme info (badge), pas pour le lien.
        mr_camp = a.get("campaign_id") or a.get("campaignId") or ""
        origin_camp = str(a.get("origin_campaign_id") or "").strip()
        mr_url = (
            f"https://app.manyreach.com/e/inbox"
            f"?sender=-1&status=&leadstatus=&autostatus=&list=-1"
            f"&search=from:{mr_email}"
            f"&campaign={mr_camp}&type=campaign&activestatus=&pagesize=25&currentpage=1&o={mr_org}"
        )
        # Adresse ORPHELINE : le prospect a répondu depuis une autre adresse que son
        # email initial → à mettre en COPIE quand Rudy réécrit à l'email initial.
        orphan = reply_from if reply_from.lower().strip() != prospect_email.lower().strip() else ""
        _mailto = "mailto:" + urllib.parse.quote(prospect_email)
        if orphan:
            _mailto += "?cc=" + urllib.parse.quote(orphan)
        # Mailbox expéditeur d'origine (le compte ManyReach qui a contacté ce
        # prospect) → c'est AVEC LUI que la conversation doit se poursuivre.
        sender_mailbox = str(a.get("_sender_mailbox") or "").strip()
        # message_id du reply → on peut répondre via l'API (champ in-app).
        msgid = str(a.get("message_id") or "").strip()
        # ORPHELIN (hors campagne) = le reply n'a pas de campaign_id → ManyReach ne
        # l'affiche nulle part dans l'inbox. C'est le SEUL cas où on propose la
        # réponse in-app via API. Les CLASSIQUES (reply dans une campagne) gardent
        # juste le lien "↗ ManyReach" qui ouvre la vraie conversation.
        hors_campagne = not mr_camp
        _open_box = (
            "var d=this.closest('.alert-row').querySelector('.alert-reply');"
            "if(d){d.open=true;var t=d.querySelector('textarea');if(t)t.focus();}"
            "return false;"
        )
        _btns = []
        if mr_camp:
            # Classique → lien inbox ManyReach (marche).
            _btns.append(
                f'<a class="alert-mr" href="{mr_url}" target="_blank" rel="noopener" '
                f'title="Ouvrir la conversation dans l\'inbox ManyReach (campagne {html.escape(str(mr_camp))})">↗ Conversation</a>'
            )
        else:
            # Orphelin → bouton qui OUVRE le champ de réponse in-app (envoi via API).
            # SANS CONDITION sur msgid depuis le 11/11 (cas philippemessager29) :
            # quand l'id du message manquait, il ne restait QUE le mailto et Rudy
            # ne pouvait pas répondre depuis le dashboard. L'id est désormais
            # retrouvé au moment de l'envoi, à partir de l'adresse du prospect.
            _btns.append(
                f'<a class="alert-mr" href="#" onclick="{_open_box}" '
                f'title="Écrire une réponse envoyée dans le fil ManyReach (email orphelin)">✍ Répondre</a>'
            )
        if hors_campagne:
            # Mailto secondaire (surtout pour copier l'orpheline en CC).
            _emhint = "Ouvrir le client mail vers l'email initial"
            if orphan:
                _emhint += f" (copie {html.escape(orphan)} en CC)"
            _btns.append(
                f'<a class="alert-mr alert-mr-sec" href="{html.escape(_mailto)}" '
                f'title="{_emhint}. Peut ne rien faire sans client mail par défaut.">✉</a>'
            )
        mr_link_html = "".join(_btns)
        frm = html.escape(prospect_email)
        orphan_chip = (
            f'<span class="alert-orphan" title="A répondu depuis cette adresse — '
            f'mets-la en copie de ta réponse">↩ {html.escape(orphan)}</span>'
            if orphan else ""
        )
        sender_chip = (
            f'<span class="alert-sender" title="Compte ManyReach qui a contacté ce prospect '
            f'— réponds avec celui-ci">via {html.escape(sender_mailbox)}</span>'
            if sender_mailbox else ""
        )
        # === MULTI-CLIENTS : badge client, triage manuel, mise en relation ===
        # L'assignation manuelle (triage) prime sur le client déduit par le bot,
        # puis fourre-tout = compte par défaut (comme le filtre du switcher).
        _assigned_cid = triage_map.get(raw_alert_id) or a.get("client_id") or _default_cid
        _client = clients_by_id.get(_assigned_cid) if _assigned_cid else None
        # "À trier" seulement si ça reste ambigu (2+ clients ET jamais assigné).
        _needs_triage = (
            bool(a.get("needs_triage"))
            and raw_alert_id not in triage_map
            and len(clients_all) >= 2
        )
        client_chip = (
            f'<span class="alert-client" title="Compte client rattaché">'
            f'👤 {html.escape(str(_client.get("name") or _client.get("id")))}</span>'
            if _client else ""
        )
        triage_html = ""
        if _needs_triage:
            _opts = "".join(
                f'<option value="{html.escape(str(c.get("id")))}">'
                f'{html.escape(str(c.get("name") or c.get("id")))}</option>'
                for c in clients_all if c.get("id")
            )
            triage_html = (
                f'<form method="POST" action="/{keyparam}" style="display:inline" '
                f'onsubmit="this.querySelector(\'button\').disabled=true;return true;">'
                f'<input type="hidden" name="action" value="assign_client">'
                f'<input type="hidden" name="alert_id" value="{alert_id}">'
                f'<input type="hidden" name="sender_mailbox" value="{html.escape(sender_mailbox)}">'
                f'<input type="hidden" name="campaign_id" value="{html.escape(str(mr_camp))}">'
                f'<select name="client_id" class="alert-triage-sel">{_opts}</select>'
                f'<button type="submit" class="alert-mr alert-mr-triage" '
                f'title="Rattacher à ce client (le bot apprend et triera seul ensuite)">à trier ✓</button>'
                f'</form>'
            )
        # "Mettre en relation" : mailto pré-rempli vers l'email du client, avec un
        # récap STRUCTURÉ (société / contact / campagne / message / à faire) — même
        # format à chaque fois pour que le transfert soit "carré" côté client.
        # Toujours affiché (même sans email client) : l'essentiel est de pouvoir
        # copier le récap ; si l'email manque, on propose de le saisir sur place.
        mise_en_relation = ""
        handoff_box = ""
        if _client:
            _phone = str(a.get("prospect_phone") or a.get("_phone_live") or "").strip()
            # Live (enrichissement) sinon valeurs FIGÉES par le bot à la création
            # de l'alerte (16/09).
            _company = str(a.get("_company") or a.get("company") or "").strip()
            _industry = str(a.get("_industry") or a.get("industry") or "").strip()
            _city = str(a.get("_city") or a.get("city") or "").strip()
            _size = str(a.get("_size") or a.get("size") or "").strip()
            _job = str(a.get("_job") or a.get("job") or "").strip()
            _pname = str(a.get("_pname") or a.get("pname") or "").strip()
            _camp_id = str(mr_camp or origin_camp or "").strip()
            # Nom lisible de la campagne (figé par le bot, ou résolu via ManyReach),
            # sinon l'ID en repli.
            _camp = (str(a.get("campaign_name") or "").strip()
                     or camp_names.get(_camp_id, _camp_id))
            # Société : "Nom - secteur, N salariés, ville" (on omet ce qui manque).
            _detail = ", ".join(x for x in [
                _industry, (f"{_size} salariés" if _size else ""), _city
            ] if x)
            _soc = (_company or "(société non renseignée)") + (f" - {_detail}" if _detail else "")
            # Contact : "Rôle/Nom - tél X - email".
            _who = _job or _pname or "Contact"
            _coords = " - ".join(x for x in [
                (f"tél {_phone}" if _phone else ""), (prospect_email or "")
            ] if x)
            _contact = _who + (f" - {_coords}" if _coords else "")
            # Message du prospect entier (Rudy 10/11) : plus de coupe a 900.
            _msg = str(a.get("reply") or "").strip()
            _recap_lines = [
                "PROSPECT INTÉRESSÉ - transfert automatique",
                "",
                f"Société  : {_soc}",
                f"Contact  : {_contact}",
            ]
            if _camp:
                _recap_lines.append(f"Campagne : {_camp}")
            _recap_lines += [
                "",
                "Message reçu :",
                (f"« {_msg} »" if _msg else "(message non disponible)"),
                "",
                "À faire de votre côté : rappeler ou répondre sous 48 h ouvrées. "
                "Le prospect sait qui vous êtes et attend votre retour.",
            ]
            _recap = "\n".join(_recap_lines)
            _subj = f"Prospect intéressé à reprendre : {_company or prospect_email}"
            _contact_email = str(_client.get("contact_email") or "").strip()
            _mer_href = (
                "mailto:" + urllib.parse.quote(_contact_email)
                + "?subject=" + urllib.parse.quote(_subj)
                + "&body=" + urllib.parse.quote(_recap)
            )
            # Bel email de transfert (HTML) + copie qui garde la mise en forme →
            # plus fiable que le mailto (qui n'ouvre pas toujours Thunderbird).
            # Historique : le plus complet entre celui figé à la création de
            # l'alerte et celui récupéré en live.
            _hist_stored = a.get("history") or []
            _hist_live = a.get("_history") or []
            _card = _handoff_email_html(
                _company, _detail, _contact, _camp, _msg,
                history=_hist_live if len(_hist_live) > len(_hist_stored) else _hist_stored)
            _uid = "ho" + str(abs(hash(raw_alert_id)) % (10 ** 9))
            _copy_ho = (
                f"var el=document.getElementById('{_uid}');"
                "var r=document.createRange();r.selectNodeContents(el);"
                "var s=window.getSelection();s.removeAllRanges();s.addRange(r);"
                "try{document.execCommand('copy');}catch(e){}"
                "s.removeAllRanges();this.textContent='\\u2713 Copié (mise en forme conservée) !';"
            )
            # Clic = ouvre le bel email ET comptabilise le transfert (+1, dédupliqué
            # côté serveur par conversation) via un POST en arrière-plan (pas de
            # rechargement → l'email reste affiché pour la copie).
            _cid_js = html.escape(str(_client.get("id") or ""))
            _cid_jsq = _js(_client.get("id") or "")   # le même, en chaîne JS
            # COMPTAGE DES TRANSFERTS : avant, seul le clic '🤝 Mettre en relation'
            # comptait. Rudy ouvre souvent directement 'Email de transfert', copie et
            # envoie -> le transfert n'etait JAMAIS compte (bilan : 7 transmis au lieu
            # du volume reel). On compte donc AUSSI l'ouverture du bloc, la copie et le
            # mailto. record_handoff() dedoublonne par conversation -> pas de doublon.
            _track_ho = (
                f"try{{fetch('/{keyparam}',{{method:'POST',headers:{{'Content-Type':"
                f"'application/x-www-form-urlencoded'}},body:'action=mark_handoff&client_id='"
                f"+encodeURIComponent({_cid_jsq})+'&prospect_email='"
                f"+encodeURIComponent({_js(prospect_email)})+'&alert_id='"
                f"+encodeURIComponent({_js(raw_alert_id)})}});}}catch(e){{}}"
            )
            _open_ho = (
                "var d=this.closest('.alert-row').querySelector('.handoff');if(d){d.open=true;}"
                f"try{{fetch('/{keyparam}',{{method:'POST',headers:{{'Content-Type':'application/x-www-form-urlencoded'}},"
                f"body:'action=mark_handoff&client_id='+encodeURIComponent({_cid_jsq})"
                f"+'&prospect_email='+encodeURIComponent({_js(prospect_email)})"
                f"+'&alert_id='+encodeURIComponent({_js(raw_alert_id)})}});}}catch(e){{}}"
                "return false;"
            )
            _dest_title = (html.escape(_contact_email) if _contact_email
                           else "ton contact (email du client à renseigner)")
            mise_en_relation = (
                f'<a class="alert-mr alert-mr-mer" href="#" onclick="{_open_ho}" '
                f'title="Prépare l\'email de transfert à envoyer à '
                f'{_dest_title} et compte ce prospect comme transmis">'
                f'🤝 Mettre en relation</a>'
            )
            if _contact_email:
                _handoff_to = (
                    f'<div class="handoff-to">À envoyer à : <b>{html.escape(_contact_email)}</b>'
                    f' · Objet suggéré : {html.escape(_subj)}</div>'
                )
            else:
                # Pas d'email client : saisie sur place, mémorisée sur la fiche client
                # (toutes ses alertes en profitent ensuite).
                _handoff_to = (
                    f'<form method="POST" action="/{keyparam}" class="handoff-to handoff-setto">'
                    '<input type="hidden" name="action" value="set_client_email">'
                    f'<input type="hidden" name="client_id" value="{_cid_js}">'
                    'À envoyer à : '
                    f'<input type="email" name="contact_email" required class="handoff-email" '
                    f'placeholder="email de {html.escape(str(_client.get("name") or "ton contact"))}">'
                    '<button type="submit" class="alert-mr alert-mr-sec">Enregistrer</button>'
                    f' · Objet suggéré : {html.escape(_subj)}</form>'
                )
            handoff_box = (
                f'<details class="handoff" ontoggle="if(this.open){{{_track_ho}}}">'
                '<summary class="handoff-sum">📨 Email de transfert (à copier)</summary>'
                '<div class="handoff-body">'
                f'{_handoff_to}'
                f'<div id="{_uid}" class="handoff-render">{_card}</div>'
                '<div class="handoff-actions">'
                f'<button type="button" class="btn-primary" onclick="{_copy_ho}{_track_ho}">📋 Copier l\'email</button>'
                f'<a class="alert-mr alert-mr-sec" href="{html.escape(_mer_href)}" '
                f'onclick="{_track_ho}" title="Ouvre ton logiciel mail (si le mailto est branché)">✉ Ouvrir dans mon mail</a>'
                '<span class="handoff-hint">Colle dans un nouveau message Thunderbird : la mise en forme est conservée.</span>'
                '</div></div></details>'
            )
        # NOT INTERESTED / UNSUBSCRIBE (Rudy 21/12) : deux boutons qui posent le
        # statut dans ManyReach (compte de la fiche, espace compris) et ferment
        # la fiche comme la croix. Ils remplacent « Réponse auto » : une réponse
        # qui arrive ici, Rudy y répond toujours lui-même. L'action « ai_close »
        # reste côté serveur, plus aucun bouton ne l'appelle.
        def _statut_btn(_statut: str, _libelle: str, _classe: str, _titre: str) -> str:
            return (
                f'<form method="POST" action="/{keyparam}" style="display:inline" '
                f'onsubmit="this.querySelector(\'button\').disabled=true;return true;">'
                f'<input type="hidden" name="action" value="statut_prospect">'
                f'<input type="hidden" name="statut" value="{_statut}">'
                f'<input type="hidden" name="prospect_id" value="{html.escape(str(a.get("prospect_id") or ""))}">'
                f'<input type="hidden" name="email" value="{html.escape(prospect_email)}">'
                f'<input type="hidden" name="client_id" value="{html.escape(str(_eff_client_id(a) or ""))}">'
                f'<input type="hidden" name="alert_id" value="{alert_id}">'
                f'<button type="submit" class="alert-mr {_classe}" title="{_titre}">{_libelle}</button>'
                f'</form>'
            )
        statut_btns = (
            '<div class="act">' + _statut_btn(
                "NotInterested", "👎 Not interested", "alert-mr-ni",
                "Passe ce prospect en « Not interested » dans ManyReach, arrête sa séquence et ferme la fiche") + '</div>'
            '<div class="act">' + _statut_btn(
                "Unsub", "🚫 Unsubscribe", "alert-mr-unsub",
                "Désinscrit ce prospect dans ManyReach (plus aucun e-mail) et ferme la fiche") + '</div>'
        )
        # ENVOYER MAQUETTE (Rudy 30/11) : le PC fabrique la maquette d'après le
        # fil, la publie sur WordPress, et le cron l'envoie 36 h après la
        # dernière réponse du prospect. Le clic ferme la discussion ici.
        maquette_btn = ""
        if str(_eff_client_id(a) or "") not in _ws_ids:
            _mf = _maq_par_email.get(prospect_email.lower().strip())
            if _mf and _mf.get("etat") in ("demandee", "en_cours", "prete", "envoi"):
                maquette_btn = (
                    '<span class="alert-mr alert-mr-maq" style="opacity:.7;cursor:default" '
                    'title="Une maquette est déjà en préparation pour ce prospect '
                    '(carte 🎨 Maquettes)">🎨 maquette en cours</span>'
                )
            else:
                _mq_confirm = (f"Préparer une maquette pour {prospect_email} et la lui envoyer "
                               f"36 h après sa dernière réponse ? La discussion sera fermée ici.").replace("'", "’")
                maquette_btn = (
                    f'<form method="POST" action="/{keyparam}" style="display:inline" '
                    f'onsubmit="if(!confirm({_js(_mq_confirm)}))return false;'
                    f'this.querySelector(\'button\').disabled=true;return true;">'
                    f'<input type="hidden" name="action" value="demande_maquette">'
                    f'<input type="hidden" name="email" value="{html.escape(prospect_email)}">'
                    f'<input type="hidden" name="prospect_id" value="{html.escape(str(a.get("prospect_id") or ""))}">'
                    f'<input type="hidden" name="message_id" value="{html.escape(msgid)}">'
                    f'<input type="hidden" name="reply_at" value="{html.escape(str(a.get("reply_at") or a.get("at") or ""))}">'
                    f'<input type="hidden" name="alert_id" value="{alert_id}">'
                    f'<button type="submit" class="alert-mr alert-mr-maq" '
                    f'title="Génère une maquette de home à partir du fil, la publie sur WordPress '
                    f'et l\'envoie 36 h après sa dernière réponse (jours ouvrés). Ferme la discussion.">'
                    f'🎨 Envoyer maquette</button></form>'
                )
        # RÉPONSE DANS MANYREACH (via API) : UNIQUEMENT pour les orphelins (hors
        # campagne) que l'UI ManyReach n'affiche pas. Les classiques se répondent
        # APPRENDRE D'UN CLIC (Rudy 14/11). « Pas une alerte » dit au bot que
        # cette réponse était un refus : il la retient, la referme, et le
        # classifieur la relira au prochain passage. C'est ce qui remplace mes
        # rattrapages de formulation au cas par cas — Éliane Zimmer, Linda
        # Kortylak, Jean Duboc et Yannick Guerton ont tous remonté à tort.
        _lecon_txt = html.escape(str(a.get("reply") or "")[:400])
        lecon_btn = (
            f'<form method="POST" action="/{keyparam}" style="display:inline" '
            f'onsubmit="this.querySelector(\'button\').disabled=true;return true;">'
            f'<input type="hidden" name="action" value="lecon">'
            f'<input type="hidden" name="verdict" value="refus">'
            f'<input type="hidden" name="alert_id" value="{alert_id}">'
            f'<input type="hidden" name="from_email" value="{html.escape(prospect_email)}">'
            f'<input type="hidden" name="extrait" value="{_lecon_txt}">'
            f'<button type="submit" class="lecon-btn" '
            f'title="Ce n\'était pas une alerte : un refus. Le bot le retient et '
            f'ne remontera plus ce genre de réponse.">🎓 pas une alerte</button>'
            f'</form>'
        )

        # via le lien "↗ ManyReach" (vraie conversation).
        reply_box = ""
        if hors_campagne:
            ph = "Ta réponse à " + prospect_email + (f" (envoyée via {sender_mailbox})" if sender_mailbox else "")
            reply_box = f"""
          <details class="alert-reply">
            <summary>✍ Répondre dans ManyReach (email orphelin)</summary>
            <form method="POST" action="/{keyparam}" onsubmit="var b=this.querySelector('button');b.disabled=true;b.innerHTML='⏳ Envoi...';return true;">
              <input type="hidden" name="action" value="reply_manyreach">
              <input type="hidden" name="message_id" value="{html.escape(msgid)}">
              <input type="hidden" name="prospect_email" value="{html.escape(prospect_email)}">
              <input type="hidden" name="client_id" value="{html.escape(str(a.get('client_id') or ''))}">
              <input type="hidden" name="from_email" value="{html.escape(sender_mailbox)}">
              <input type="hidden" name="alert_id" value="{alert_id}">
              <textarea name="body" rows="4" placeholder="{html.escape(ph)}" required></textarea>
              <div class="alert-reply-actions">
                <span class="alert-reply-hint">Envoyé via l'API ManyReach (fil correct{', compte ' + html.escape(sender_mailbox) if sender_mailbox else ''}).{' Copie l’orpheline ' + html.escape(orphan) + ' manuellement si besoin.' if orphan else ''}</span>
                <button type="submit" class="btn-primary">Envoyer</button>
              </div>
            </form>
          </details>"""
        return f"""
        <div class="alert-row">
          <div class="alert-head">
            <span class="alert-intent" style="color:{intent_color};background:{intent_color}1a;border:1px solid {intent_color}33">{html.escape(intent_label)}</span>
            <a class="alert-email" href="{html.escape(_mailto)}">{frm}</a>
            {client_chip}
            {orphan_chip}
            {sender_chip}
            {triage_html}
            <span class="alert-when">{when}</span>
            {_retard}
          </div>
          <div class="alert-actions">
            <div class="act act-conv">{mr_link_html}</div>
            <div class="act">{mise_en_relation}</div>
            {statut_btns}
            <div class="act">{maquette_btn}</div>
            <div class="act">{lecon_btn}</div>
            <div class="act act-x">
              <form method="POST" action="/{keyparam}" onsubmit="this.querySelector('button').disabled=true;return true;">
                <input type="hidden" name="action" value="dismiss_alert">
                <input type="hidden" name="alert_id" value="{alert_id}">
                <button type="submit" class="alert-dismiss" title="Marquer comme traité (cache cette alerte)">✕</button>
              </form>
            </div>
          </div>
          <div class="alert-msg">{reply_txt}</div>
          {reply_box}
          {handoff_box}
        </div>"""

    def _sent_row(a: dict) -> str:
        intent = a.get("intent", "")
        intent_label, intent_color = _INTENT_FR.get(intent, (intent, "#64748b"))
        when = _time_fr(a.get("at", ""))
        frm = html.escape(str(a.get("from", "")))
        # Macaron Répondu / Sans réponse : "replied" stocké par le bot ; pour les
        # vieilles entrées, on déduit du champ response ("(pas de réponse…)" = skip).
        replied = a.get("replied")
        if replied is None:
            replied = not str(a.get("response", "")).strip().startswith("(pas de réponse")
        if replied:
            badge = '<span class="sent-tag sent-yes" title="Une réponse a été envoyée au prospect">Répondu</span>'
        else:
            badge = ('<span class="sent-tag sent-no" title="Aucune réponse envoyée '
                     '(le bot a jugé inutile de répondre) — à creuser si le message était cordial">Sans réponse</span>')
        # Lien ManyReach vers la conversation (comme les alertes).
        mr_org = _mr_org_for(a)   # espace du prospect (sinon Unibox par défaut)
        _pemail = urllib.parse.quote(str(a.get("prospect_email") or a.get("from") or ""))
        _camp = a.get("campaign_id") or a.get("campaignId") or ""
        _scope = f"&campaign={_camp}&type=campaign" if _camp else "&campaign=&type="
        mr_url = (
            f"https://app.manyreach.com/e/inbox?sender=-1&status=&leadstatus=&autostatus=&list=-1"
            f"&search=from:{_pemail}{_scope}&activestatus=&pagesize=25&currentpage=1&o={mr_org}"
        )
        mr_link = (
            f'<a class="sent-mr" href="{mr_url}" target="_blank" rel="noopener" '
            f'title="Ouvrir la conversation dans ManyReach">↗</a>'
        )
        # L'AUTRE SENS DE L'APPRENTISSAGE (Rudy 14/11) : une réponse traitée en
        # silence ou en réponse type qui MÉRITAIT de remonter. Un clic, et le
        # classifieur la relira au prochain passage. Cas Kalli Tantra : une
        # objection métier classée « pas intéressé ».
        _lx = html.escape(str(a.get("reply") or "")[:400])
        _lemail = html.escape(str(a.get("prospect_email") or a.get("from") or ""))
        lecon_up = (
            f'<form method="POST" action="/{keyparam}" style="display:inline" '
            f'onsubmit="this.querySelector(\'button\').disabled=true;return true;">'
            f'<input type="hidden" name="action" value="lecon">'
            f'<input type="hidden" name="verdict" value="alerte">'
            f'<input type="hidden" name="from_email" value="{_lemail}">'
            f'<input type="hidden" name="extrait" value="{_lx}">'
            f'<button type="submit" class="sent-mr" style="border:none;background:none;cursor:pointer" '
            f'title="Ça aurait dû remonter en alerte. Le bot le retient.">🎓</button>'
            f'</form>'
        ) if str(a.get("reply") or "").strip() else ""
        return f"""<div class="sent-row">
          <span class="sent-when">{when}</span>
          <span class="sent-pill" style="color:{intent_color};border:1px solid {intent_color}40">{html.escape(intent_label)}</span>
          <span class="sent-email">{frm}</span>
          {badge}
          {mr_link}
          {lecon_up}
        </div>"""

    def _error_row(a: dict) -> str:
        when = _time_fr(a.get("at", ""))
        frm = html.escape(str(a.get("from", "")))
        status = html.escape(str(a.get("status", "")))[:200]
        err_alert_id = html.escape(f"{a.get('at', '')}|{(a.get('from') or '').lower()}")
        return f"""<div class="error-row">
          <div class="error-head">
            <span class="error-when">{when}</span>
            <span class="error-email">{frm}</span>
            <form method="POST" action="/{keyparam}" style="display:inline;margin-left:auto" onsubmit="this.querySelector('button').disabled=true;return true;">
              <input type="hidden" name="action" value="dismiss_alert">
              <input type="hidden" name="alert_id" value="{err_alert_id}">
              <button type="submit" class="alert-dismiss" title="Cacher cette erreur">✕</button>
            </form>
          </div>
          <div class="error-msg">{status}</div>
        </div>"""

    # Filtre compte (switcher) : ne garde que les entrées du client sélectionné.
    if sel_client:
        alerts = [a for a in alerts if _eff_client_id(a) == sel_client]
        sent_list = [a for a in sent_list if _eff_client_id(a) == sel_client]

    # RÉPONSES ILLISIBLES : ManyReach ne renvoie pas le texte de certains replies
    # (bug côté ManyReach, replies formatés Gmail → body vide via l'API, même en
    # fullBodies). Le bot ne peut pas les lire → il les alerte (jamais deviner).
    # ⚠️ Elles RESTENT dans "Alertes à traiter" (feedback Rudy 13/08 : une carte
    # séparée "à lire" faisait RATER des leads chauds — ex. lp@saeclaire.fr
    # "Pourquoi pas, demain 11h" = un RDV, illisible via l'API, planqué à part).
    # _alert_row les marque "📭 À lire dans ManyReach" + fournit le lien ManyReach.
    _UNREADABLE = "message reçu mais illisible via l'api"

    # NOMS DE CAMPAGNE pour l'email de transfert (ID → nom lisible). Résolus via
    # ManyReach get_campaign, mis en cache KV 7 j (les noms bougent peu). Rudy veut
    # le vrai nom ("Peintres en Bâtiment v2"), pas l'ID (102336).
    # ESPACES (16/09) : une campagne Cmaclim n'existe que dans son workspace → la
    # résoudre avec la clé de l'espace (sinon « 111235 » au lieu du nom). v3 =
    # invalide les « - » (introuvable) mis en cache avec la mauvaise clé.
    _camp_owner: dict[str, str] = {}
    for a in alerts:
        _k = str(a.get("campaign_id") or a.get("origin_campaign_id") or "").strip()
        if _k and _k not in _camp_owner:
            _camp_owner[_k] = str(_eff_client_id(a) or "")
    _camp_ids = set(_camp_owner)
    _camp_todo = []
    for _cid in _camp_ids:
        _cn = kvstore.cache_get(f"mrcamp:v3:{_cid}")
        if _cn is not None:  # HIT (nom ou "-" = introuvable) → pas de refetch
            if _cn and _cn != "-":
                camp_names[_cid] = _cn
        else:
            _camp_todo.append(_cid)
    _camp_todo = _camp_todo[:10]  # plafond dur par render
    if _camp_todo and _budget_left() > 12:  # skip si le render traîne déjà
        try:
            from concurrent.futures import ThreadPoolExecutor
            from src.manyreach import ManyReachClient, workspace_api_keys
            _cc = ManyReachClient(timeout=6.0)
            _wk = workspace_api_keys()
            _cc_space = {
                _o: ManyReachClient(api_key=_wk[_o], timeout=6.0)
                for _o in {_camp_owner.get(c, "") for c in _camp_todo} if _o in _wk
            }

            def _resolve_camp(cid):
                try:
                    _mc = _cc_space.get(_camp_owner.get(cid, "")) or _cc
                    _data = _mc.get_campaign(int(cid))
                    _nm = (_data.get("name") if isinstance(_data, dict) else "") or ""
                except Exception:  # noqa: BLE001
                    _nm = ""
                kvstore.cache_set(f"mrcamp:v3:{cid}", _nm or "-", 7 * 24 * 3600)
                if _nm:
                    camp_names[cid] = readable_text(_nm)

            try:
                with ThreadPoolExecutor(max_workers=6) as _ex:
                    list(_ex.map(_resolve_camp, _camp_todo))
            finally:
                for _c in [_cc, *_cc_space.values()]:
                    _c.close()
        except Exception:  # noqa: BLE001
            pass

    # Sections HTML
    # === GROUPAGE PAR ESPACE (demande Rudy 26/08) ===
    # Rudy veut TOUT traiter sur la MÊME page, mais avec les alertes et les envois
    # SÉPARÉS par espace (compte client). Quand aucun compte n'est sélectionné dans
    # le switcher et qu'il y a au moins 2 comptes, on insère un sous-titre par
    # espace au lieu d'une liste à plat. Avec le filtre actif (ou un seul compte),
    # on garde l'affichage à plat d'avant.
    def _grouped(items: list, row_fn, cap: int, empty_lbl: str) -> str:
        """Un bloc par espace. TOUS les comptes ont leur bloc, meme sans aucune
        ligne : sinon un espace calme disparait de la page et on ne sait plus
        s'il est vide ou casse. Le bloc "A trier" n'apparait que s'il est occupe.
        """
        if sel_client or len(clients_all) < 2:
            return "".join(row_fn(a) for a in items[:cap])
        # Plafond PAR COMPTE (15/09) : appliqué avant la répartition, les 25
        # alertes les plus récentes de Webmarketing Conseil évinçaient celles de
        # Cmaclim (cas école Major : 2e message jamais affiché).
        _buckets: dict[str, list] = {}
        for _a in items:
            _b = _buckets.setdefault(_eff_client_id(_a) or "", [])
            if len(_b) < cap:
                _b.append(_a)
        # Ordre : compte par defaut d'abord, puis alphabetique — stable d'un
        # rafraichissement a l'autre (un ordre par volume ferait sauter les
        # blocs de place des qu'une alerte arrive).
        _order = sorted(
            (c.get("id") for c in clients_all if c.get("id")),
            key=lambda cid: (0 if cid == _default_cid else 1, str(cid)),
        )
        if _buckets.get(""):
            _order.append("")
        _out = []
        for _cid in _order:
            _lst = _buckets.get(_cid, [])
            _c = clients_by_id.get(_cid)
            _nm = html.escape(str((_c or {}).get("name") or "À trier"))
            _out.append(
                f'<div class="space-hdr" style="display:flex;align-items:center;gap:8px;'
                f'margin:16px 0 8px;padding-bottom:6px;border-bottom:1px solid #e7ddc4">'
                f'<span style="font-size:12px;letter-spacing:.08em;text-transform:uppercase;'
                f'color:#a07520;font-weight:700">👤 {_nm}</span>'
                f'<span style="font-size:11px;color:#8c8678">{len(_lst)}</span></div>'
            )
            if _lst:
                _out.extend(row_fn(a) for a in _lst)
            else:
                _out.append(
                    '<div style="font-size:12.5px;color:#a39c8c;padding:6px 2px 2px">'
                    + html.escape(empty_lbl) + "</div>"
                )
        return "".join(_out)

    alerts_html = _grouped(alerts, _alert_row, max(1, len(alerts)), "Aucune alerte pour cet espace.") if alerts else ""

    # LIGNE DE SANTÉ (Rudy 19/10) : combien d'alertes le KV contient vraiment,
    # combien on en relit, combien sont masquées. Sans elle, une alerte écrite
    # mais jamais affichée ne laisse aucune trace nulle part.
    _as = _alert_stats or {}
    _tot_kv = _as.get("total", -1)
    _anomalie = (_as.get("chunks_ko") or 0) > 0 or (
        _tot_kv > 0 and _as.get("lues", 0) < _tot_kv)
    _alert_health = (
        '<div style="margin-top:14px;font-size:12px;color:'
        + ("#b45309" if _anomalie else "#a39c8c") + '">'
        + ("⚠️ " if _anomalie else "🔧 ")
        + f"lecture des alertes : {_as.get('lues', 0)} relue(s) sur "
        + (f"{_tot_kv} en base" if _tot_kv >= 0 else "un total inconnu")
        + f" · {_as.get('masquees', 0)} masquée(s) par ✕"
        + (f" · {_as['etrangeres']} hors périmètre" if _as.get("etrangeres") else "")
        + (f" · {_as['illisibles']} illisible(s)" if _as.get("illisibles") else "")
        + (" · <b>une tranche de lecture a échoué</b> : des alertes anciennes "
           "sont invisibles, dis-le-moi" if (_as.get("chunks_ko") or 0) else "")
        + "</div>"
    )
    if not alerts_html:
        alerts_html = '<div class="empty-section">Aucune alerte à traiter — tu es à jour ✓</div>'
    sent_html = _grouped(sent_list, _sent_row, 40, "Aucun envoi pour cet espace.") if sent_list else ""
    if not sent_html:
        sent_html = '<div class="empty-section">Aucun envoi récent.</div>'
    errors_html = "".join(_error_row(a) for a in error_list[:5])

    # === CHALLENGES ANTISPAM (MailInBlack & co) — section bas de page ===
    # Dédup par expéditeur du challenge (le même portail peut relancer à chaque
    # cron tant que Rudy n'a pas cliqué) : on garde l'entrée la plus récente.
    # Vieilles entrées qui étaient en réalité des BOUNCES (loguées comme challenge
    # avant le fix de détection) : on les écarte à l'affichage via leur sujet.
    _bounce_subj = ("undelivered", "returned to sender", "delivery status",
                    "mail delivery", "delivery failure", "mailer-daemon")
    _chal_seen: set[str] = set()
    _chal_dedup = []
    for a in challenge_list:  # challenge_list est déjà du plus récent au plus ancien
        k = (a.get("from") or "").lower().strip()
        if not k or k in _chal_seen:
            continue
        if any(b in str(a.get("subject") or "").lower() for b in _bounce_subj):
            continue  # c'était un bounce, pas un challenge
        _chal_seen.add(k)
        _chal_dedup.append(a)

    # RÉSOLUTION DU LIEN DE VALIDATION (le bot stocke souvent validation_url vide).
    # ⚠️ PERF : appels ManyReach EN PARALLÈLE, PLAFONNÉS, avec CACHE NÉGATIF —
    # sinon les captchas sans lien récupérable étaient refetchés à CHAQUE render
    # (jusqu'à 30 appels série de 10s) → timeout Vercel → page blanche.
    _chal_todo = []
    import hashlib as _hl
    for a in _chal_dedup[:20]:
        if str(a.get("validation_url") or "").strip():
            continue
        _fr, _su = str(a.get("from") or ""), str(a.get("subject") or "")
        # v4 : la résolution RE-CONTRÔLE aussi la détection (purge des faux
        # positifs type autocars-groussin, vrai refus loggé à tort en challenge).
        _hk = "mrchallenge:v4:" + _hl.md5((_fr + "|" + _su).encode()).hexdigest()[:16]
        _cu = kvstore.cache_get(_hk)
        if _cu is not None:  # cache HIT
            if _cu == "DEAD":
                a["_dead"] = True            # re-contrôlé : plus un challenge → écarté
            elif _cu and _cu != "-":
                a["validation_url"] = _cu    # lien de validation récupéré
            # "-" = vrai challenge mais lien non récupérable → on garde, sans lien.
            continue
        _chal_todo.append((a, _fr, _su, _hk))
    _chal_todo = _chal_todo[:6]  # plafond dur par render
    if _chal_todo and _budget_left() > 10:  # skip si le render traîne déjà
        try:
            from concurrent.futures import ThreadPoolExecutor
            from src.manyreach import ManyReachClient
            _mc = ManyReachClient(timeout=6.0)

            def _resolve(item):
                a, fr, su, hk = item
                try:
                    filt, u = _mc.revalidate_challenge(fr, su)
                except Exception:  # noqa: BLE001
                    filt, u = None, None
                if filt == "":
                    # Trouvé MAIS plus un challenge (faux positif) → purge + dismiss
                    # définitif pour qu'il ne réapparaisse plus.
                    a["_dead"] = True
                    kvstore.cache_set(hk, "DEAD", 24 * 3600)
                    try:
                        kvstore.dismiss_alert(
                            f"{a.get('at', '')}|{(a.get('from') or '').lower()}"
                        )
                    except Exception:  # noqa: BLE001
                        pass
                elif filt:
                    # Toujours un vrai challenge : cache le lien (ou "-" si absent).
                    kvstore.cache_set(hk, u or "-", 6 * 3600)
                    if u:
                        a["validation_url"] = u
                # filt None → indéterminé (aléa API/introuvable) : on ne cache rien,
                # on retentera au prochain render (jamais de purge sur un doute).

            try:
                with ThreadPoolExecutor(max_workers=6) as _ex:
                    list(_ex.map(_resolve, _chal_todo))
            finally:
                _mc.close()
        except Exception:  # noqa: BLE001
            pass

    # Écarte les faux positifs re-contrôlés (vrais refus/bounces mal logués en
    # challenge avant les correctifs de détection) — ils sont aussi dismissés en KV.
    _chal_dedup = [a for a in _chal_dedup if not a.get("_dead")]

    def _challenge_row(a: dict) -> str:
        when = _time_fr(a.get("at", ""))
        _frm_raw = str(a.get("from", ""))
        _dest_raw = str(a.get("destination_mailbox") or a.get("mailinblack_destination") or "")
        frm = html.escape(_frm_raw)
        dest = html.escape(_dest_raw)
        filt = html.escape(str(a.get("challenge_filter") or "MailInBlack"))
        vurl = str(a.get("validation_url") or "").strip()
        chal_id = html.escape(f"{a.get('at', '')}|{(a.get('from') or '').lower()}")
        # 📨 Ouvrir l'email : TOUJOURS présent (Rudy 15/12) — chaque email qui
        # demande une validation manuelle doit s'ouvrir en un clic. L'API
        # ManyReach supprime presque toujours le lien de validation : on ouvre
        # l'email du filtre dans l'Unibox (même format de lien que les alertes).
        # Les boîtes d'envoi sont chez OVH, pas Gmail : un deep-link Gmail ne
        # mène nulle part.
        _camp = a.get("campaign_id") or a.get("campaignId") or ""
        _scope = f"&campaign={_camp}&type=campaign" if _camp else "&campaign=&type="
        _mr = (
            f"https://app.manyreach.com/e/inbox?sender=-1&status=&leadstatus=&autostatus=&list=-1"
            f"&search=from:{urllib.parse.quote(_frm_raw)}{_scope}"
            f"&activestatus=&pagesize=25&currentpage=1&o={_mr_org_for(a)}"
        )
        action_html = (
            f'<a class="sent-mr" style="background:#a855f7;color:#fff;border-radius:6px;'
            f'padding:4px 12px;font-size:12px;font-weight:600;text-decoration:none" '
            f'href="{html.escape(_mr)}" target="_blank" rel="noopener" '
            f'title="Ouvre l\'email de {frm} dans ManyReach — clique le lien de validation '
            f'dans cet email (boîte qui a reçu le challenge : {dest}).">'
            f'📨 Ouvrir l\'email</a>'
        )
        if vurl and vurl.lower().startswith(("http://", "https://")):
            # Rare : le lien de validation a survécu → validation directe en plus.
            action_html += (
                f'<a class="sent-mr val-go" style="background:#fff;color:#a855f7;border:1px solid #a855f7;'
                f'border-radius:6px;padding:3px 11px;font-size:12px;font-weight:600;text-decoration:none" '
                f'href="{html.escape(vurl)}" target="_blank" rel="noopener" '
                f'title="Ouvre directement la page de validation du filtre — passe le captcha et ton email est délivré">'
                f'🔓 Valider</a>'
            )
        if dest:
            action_html += (
                f'<span class="sent-email" style="font-size:11px;color:#8c8678" '
                f'title="Boîte d\'envoi qui a reçu le challenge">→ {dest}</span>'
            )
        return f"""<div class="sent-row">
          <span class="sent-when">{when}</span>
          <span class="sent-pill" style="color:#a855f7;border:1px solid #a855f740">{filt}</span>
          <span class="sent-email" title="Portail qui bloque ton email — le préfixe indique le prospect">{frm}</span>
          {action_html}
          <form method="POST" action="/{keyparam}" style="display:inline" onsubmit="this.querySelector('button').disabled=true;return true;">
            <input type="hidden" name="action" value="dismiss_alert">
            <input type="hidden" name="alert_id" value="{chal_id}">
            <button type="submit" class="alert-dismiss" title="Marquer comme validé / ignoré">✕</button>
          </form>
        </div>"""

    challenges_html = "".join(_challenge_row(a) for a in _chal_dedup[:30])
    # Bouton de rattrapage (toujours visible, même sans challenge en attente) :
    # scanne les réponses récentes CÔTÉ VERCEL et importe les challenges ici. Le
    # backfill ne peut pas tourner en local (token KV d'écriture jamais exporté).
    _backfill_form = (
        f'<form method="POST" action="/{keyparam}" style="display:inline-flex;gap:6px;align-items:center" '
        f'onsubmit="var b=this.querySelector(\'button\');b.disabled=true;b.textContent=\'Import en cours…\';return true;">'
        f'<input type="hidden" name="action" value="backfill_challenges">'
        f'<label style="font-size:12px;color:#8c8678">Importer les challenges des '
        f'<input type="number" name="days" value="14" min="1" max="60" style="width:52px;padding:3px 6px;border:1px solid #ddd;border-radius:6px"> derniers jours</label>'
        f'<button type="submit" class="btn-save" style="background:#a855f7">🛡 Importer</button>'
        f'</form>'
    )
    # VALIDATIONS RELEVÉES DANS LES BOÎTES D'ENVOI (Rudy 16/12). ManyReach ne nous
    # transmet pas ces emails : le PC les lit à la source et dépose le lien ici.
    from datetime import datetime as _dtv, timezone as _tzv  # noqa: PLC0415
    try:
        from src import validations as _val
        _val_fiches = [f for f in _val.a_valider()
                       if f"validation|{f['id']}" not in dismissed
                       and (not sel_client or (f.get("client_id") or _default_cid) == sel_client)]
        _val_releve = _val.dernier_releve()
    except Exception:  # noqa: BLE001
        _val_fiches, _val_releve = [], ""

    def _validation_row(f: dict) -> str:
        _lien = str(f.get("lien") or "")
        _reste = ""
        _fin = str(f.get("expire_le") or "")
        if _fin:
            try:
                _mn = int((_dtv.fromisoformat(_fin.replace("Z", "+00:00"))
                           - _dtv.now(_tzv.utc)).total_seconds() // 60)
                _reste = (f" · encore {_mn} min" if _mn < 120
                          else f" · encore {_mn // 60} h" if _mn < 2880 else f" · encore {_mn // 1440} j")
            except (ValueError, TypeError):
                _reste = ""
        if _val.lien_sur(_lien):
            _act = (f'<a class="sent-mr val-go" style="background:#a855f7;color:#fff;border-radius:6px;'
                    f'padding:4px 12px;font-size:12px;font-weight:600;text-decoration:none" '
                    f'href="{html.escape(_lien)}" target="_blank" rel="noopener noreferrer" '
                    f'title="Ouvre la page de validation de l\'antispam">🔓 Valider</a>')
        else:
            _act = '<span class="sent-email" style="font-size:11px">filtre inconnu : à valider depuis la boîte</span>'
        return f"""<div class="sent-row">
          <span class="sent-when">{_time_fr(f.get("recu_le", ""))}</span>
          <span class="sent-pill" style="color:#a855f7;border:1px solid #a855f740">{html.escape(str(f.get("filtre") or "Antispam"))}</span>
          <span class="sent-email" title="{html.escape(str(f.get("sujet") or ""))}">{html.escape(str(f.get("contact") or "?"))}</span>
          {_act}
          <span class="sent-email" style="font-size:11px;color:#8c8678" title="Boîte d'envoi bloquée">→ {html.escape(str(f.get("boite") or ""))}{_reste}</span>
          <form method="POST" action="/{keyparam}" style="display:inline" onsubmit="this.querySelector('button').disabled=true;return true;">
            <input type="hidden" name="action" value="dismiss_alert">
            <input type="hidden" name="alert_id" value="{html.escape('validation|' + str(f['id']))}">
            <button type="submit" class="alert-dismiss" title="Validé ou ignoré">✕</button>
          </form>
        </div>"""

    _val_html = "".join(_validation_row(f) for f in _val_fiches[:100])
    _val_note = (f"Boîtes relevées pour la dernière fois le {_time_fr(_val_releve)}."
                 if _val_releve else "Aucun relevé des boîtes reçu pour l'instant.")
    _chal_rows = (_val_html + challenges_html) or '<div class="empty-section">Aucune validation en attente.</div>'
    challenges_card = f"""
  <div class="card">
    <h2>🛡 Challenges antispam à valider <span class="badge">{len(_val_fiches) + len(_chal_dedup)}</span></h2>
    <div class="alert-explain">
      Ces filtres (MailInBlack, Buzzee, HUMail, SpamRock…) <b>bloquent ton email tant que tu n'as pas validé</b>.
      <b>🔓 Valider</b> ouvre directement leur page : passe le contrôle, l'email est délivré.
      Clique ensuite <b>✕</b> pour retirer la ligne. Les liens expirés disparaissent seuls.<br>
      {_val_note}
    </div>
    <div style="margin:6px 0 12px">{_backfill_form}</div>
    {_chal_rows}
  </div>"""

    # === RENDEZ-VOUS DONNÉS PAR LES PROSPECTS (Rudy 16/11) ===
    # « Je pense, 1er trimestre 2027. » La date est notée, la relance partira
    # toute seule le moment venu. Elle est affichée ici pour une raison simple :
    # une relance programmée qu'on ne voit pas est une relance qu'on ne peut pas
    # annuler, et certaines deviennent caduques (RDV pris ailleurs, client
    # signé, boîte morte).
    try:
        _rdvs = (kvstore.relances() if kvstore.kv_available() else []) or []
    except Exception:  # noqa: BLE001
        _rdvs = []
    if not isinstance(_rdvs, list):
        _rdvs = []
    _rdv_rows = []
    from datetime import datetime as _dtr, timezone as _tzr  # noqa: PLC0415
    _today = _dtr.now(_tzr.utc).date().isoformat()
    _rendu_iso = _dtr.now(_tzr.utc).isoformat()
    _JS_OFF = "this.querySelector('button').disabled=true;return true;"
    for _r in _rdvs:
        _rem = html.escape(str(_r.get("email") or ""))
        _rle = str(_r.get("le") or "")
        _rdit = html.escape(str(_r.get("dit") or ""))
        _du = _rle <= _today
        _col = "#b45309" if _du else "#3b6fd4"
        _lbl = html.escape(_time_fr_jour(_rle)) + (" — à envoyer" if _du else "")
        _rdv_rows.append(
            '<div class="sent-row">'
            + f'<span class="sent-pill" style="color:{_col};border:1px solid {_col}40">{_lbl}</span>'
            + f'<span class="sent-email">{_rem}</span>'
            + f'<span class="sent-when" style="flex:1">{_rdit}</span>'
            + f'<form method="POST" action="/{keyparam}" style="display:inline" onsubmit="{_JS_OFF}">'
            + '<input type="hidden" name="action" value="drop_relance">'
            + f'<input type="hidden" name="email" value="{_rem}">'
            + '<button type="submit" class="alert-dismiss" '
            + 'title="Annuler ce rendez-vous : aucune relance ne partira">✕</button>'
            + '</form></div>'
        )
    # Ajout a la main : le bot ne note que ce qu'il lit APRES ce correctif, et
    # une date donnee au telephone n'arrive jamais par email. Sans ce champ,
    # le premier cas qui a motive tout ceci (Eric Edouard, deja traite) serait
    # reste sur le carreau.
    _rdv_vide = ('<div class="empty-section">Aucune relance programmée. '
                 "Le bot en ajoute une des qu'un prospect dit lui-meme quand le "
                 "rappeler.</div>")
    _rdv_add = (
        f'<form method="POST" action="/{keyparam}" '
        f'style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin-top:10px" '
        f'onsubmit="{_JS_OFF}">'
        + '<input type="hidden" name="action" value="plan_relance">'
        + '<input type="email" name="email" placeholder="email du prospect" required '
          'style="flex:1;min-width:200px;padding:5px 8px;border:1px solid #ddd;border-radius:6px">'
        + '<input type="date" name="le" required '
          'style="padding:5px 8px;border:1px solid #ddd;border-radius:6px">'
        + '<input type="text" name="dit" placeholder="ce qu&#39;il a dit (facultatif)" '
          'style="flex:1;min-width:180px;padding:5px 8px;border:1px solid #ddd;border-radius:6px">'
        + '<button type="submit" class="btn-save">📅 Programmer</button>'
        + '</form>'
    )
    # La carte « Ils attendent TA réponse » a été retirée le 23/11, a la
    # demande de Rudy : « je ne vois pas a quoi ca sert ». Elle melangeait des
    # rebonds, des repondeurs d'absence et de vraies pistes, et demandait un
    # troisieme tri a la main. Sa regle : soit le contact est relance par le
    # systeme, soit c'est termine. Les vraies reponses remontent deja en
    # alertes ; les relances sont assurees par Lead Finder.
    attentes_card = ""

    # SANTÉ DU MOTEUR DE RELANCE (Rudy 19/11). Le 19/11, relevé sur 324 fils :
    # 10 relances parties, 149 dues. Le cron tournait pourtant tous les jours —
    # mais rien n'était écrit nulle part, donc personne ne pouvait le voir.
    # Cette ligne existe pour que ce silence ne se reproduise pas.
    try:
        _br = kvstore.get_bump_run() if kvstore.kv_available() else {}
    except Exception:  # noqa: BLE001
        _br = {}
    if not isinstance(_br, dict):
        _br = {}
    if _br.get("at"):
        _bq = _time_fr(str(_br.get("at")))
        try:
            _bh = (_dtr.now(_tzr.utc) - _dtr.fromisoformat(str(_br["at"]))).total_seconds() / 3600
        except Exception:  # noqa: BLE001
            _bh = 0.0
        _bko = _bh > 30  # un passage par jour attendu : 30 h = quelque chose cloche
        _bump_health = (
            '<div style="margin-top:10px;font-size:12px;color:'
            + ("#b45309" if _bko else "#a39c8c") + '">'
            + ("⚠️ " if _bko else "🔧 ")
            + f"moteur de relance : dernier passage {html.escape(_bq)}, "
            + f"{_br.get('examines', 0)} prospect(s) examiné(s), "
            + f"{_br.get('envoyees', 0)} relance(s) envoyée(s) · "
            + f"{_br.get('du_jour', 0)}/{_br.get('plafond', '?')} aujourd'hui"
            + (" · <b>plus de 30 h sans passage</b> : le cron ne tourne plus"
               if _bko else "")
            + "</div>"
        )
    else:
        _bump_health = (
            '<div style="margin-top:10px;font-size:12px;color:#b45309">'
            "⚠️ moteur de relance : <b>aucun passage enregistré</b>. "
            "Soit le cron n'appelle plus /api/bumps, soit il échoue avant la fin."
            "</div>"
        )

    # 🎨 MAQUETTES DEMANDÉES (Rudy 30/11). Ce que le bouton a lancé, où ça en
    # est, quand ça part — et si le PC, seul à pouvoir les fabriquer, est allumé.
    _MAQ_ETATS = {
        "demandee": ("en attente du PC", "#b45309"),
        "en_cours": ("fabrication en cours", "#3b6fd4"),
        "prete": ("prête, envoi programmé", "#7c3aed"),
        "envoi": ("envoi en cours", "#7c3aed"),
        "envoyee": ("envoyée", "#15803d"),
        "echec": ("échec, nouvel essai", "#d4493f"),
        "annulee": ("annulée", "#a39c8c"),
    }
    _maq_rows = []
    for _f in _maq_fiches:
        if not isinstance(_f, dict):
            continue
        _et = str(_f.get("etat") or "")
        _fin = _et in ("envoyee", "annulee")
        _ref = str(_f.get("envoyee_le") or _f.get("maj_le") or _f.get("demandee_le") or "")
        try:
            if _fin and (_dtr.now(_tzr.utc) - _dtr.fromisoformat(_ref)).days > 10:
                continue
        except Exception:  # noqa: BLE001
            pass
        _lbl_m, _col_m = _MAQ_ETATS.get(_et, (_et, "#64748b"))
        if _et == "echec" and int(_f.get("essais") or 0) >= 3:
            _lbl_m = "échec définitif"
        _det = []
        if _f.get("lien"):
            _l = html.escape(str(_f["lien"]))
            _det.append(f'<a href="{_l}" target="_blank" rel="noopener">voir la maquette</a>')
        if _et == "prete" and _f.get("echeance"):
            _det.append("part le " + html.escape(_time_fr(str(_f["echeance"]))))
        if _et == "envoyee" and _f.get("envoyee_le"):
            _det.append("partie le " + html.escape(_time_fr(str(_f["envoyee_le"]))))
        if _f.get("prix"):
            _det.append("avec les tarifs")
        if _f.get("modele"):
            _det.append(html.escape(str(_f["modele"])))
        if _f.get("erreur") and _et in ("echec", "prete", "en_cours"):
            _det.append('<span style="color:#d4493f">' + html.escape(str(_f["erreur"])[:160]) + "</span>")
        _maq_rows.append(
            '<div class="sent-row">'
            + f'<span class="sent-pill" style="color:{_col_m};border:1px solid {_col_m}40">{html.escape(_lbl_m)}</span>'
            + f'<span class="sent-email">{html.escape(str(_f.get("email") or ""))}</span>'
            + f'<span class="sent-when" style="flex:1">{" · ".join(_det)}</span>'
            + ("" if _fin else (
                f'<form method="POST" action="/{keyparam}" style="display:inline" '
                f'onsubmit="if(!confirm(\'Annuler cette maquette ? Rien ne sera envoyé.\'))return false;{_JS_OFF}">'
                + '<input type="hidden" name="action" value="annuler_maquette">'
                + f'<input type="hidden" name="email" value="{html.escape(str(_f.get("email") or ""))}">'
                + '<button type="submit" class="alert-dismiss" title="Annuler : rien ne sera envoyé">✕</button>'
                + '</form>'))
            + '</div>'
        )
    _pc = {}
    try:
        _pc = _maqm.dernier_battement() if kvstore.kv_available() else {}
    except Exception:  # noqa: BLE001
        _pc = {}
    _attente = [f for f in _maq_fiches if isinstance(f, dict) and f.get("etat") == "demandee"]
    _pc_txt = ""
    if _pc.get("at"):
        try:
            _pc_min = int((_dtr.now(_tzr.utc) - _dtr.fromisoformat(str(_pc["at"]))).total_seconds() // 60)
        except Exception:  # noqa: BLE001
            _pc_min = 0
        _pc_ko = _pc_min > 40
        _pc_txt = (
            '<div style="margin-top:10px;font-size:12px;color:' + ("#b45309" if _pc_ko else "#a39c8c") + '">'
            + ("⚠️ " if _pc_ko else "🖥️ ")
            + f"PC vu il y a {_pc_min // 60} h {_pc_min % 60:02d} min"
            + (" · <b>allume-le</b> : lui seul fabrique les maquettes" if (_pc_ko and _attente) else "")
            + "</div>"
        )
    elif _attente:
        _pc_txt = ('<div style="margin-top:10px;font-size:12px;color:#b45309">⚠️ le PC n\'a encore '
                   "jamais pris de demande : la tâche planifiée « Maquettes auto » n'est pas installée.</div>")
    maquettes_card = "" if not (_maq_rows or _pc_txt) else f"""
  <div class="card">
    <h2>🎨 Maquettes <span class="badge">{len(_maq_rows)}</span></h2>
    <div class="alert-explain">
      Lancées par <b>🎨 Envoyer maquette</b> : le PC fabrique la maquette, la publie sur
      WordPress, puis elle part toute seule <b>36 h après la dernière réponse</b> du
      prospect (jours ouvrés, 9 h – 19 h). <b>✕</b> pour annuler avant l'envoi.
    </div>
    {"".join(_maq_rows) or '<div class="empty-section">Aucune maquette en cours.</div>'}
    {_pc_txt}
  </div>"""

    relances_card = f"""
  <div class="card">
    <h2>📅 Relances programmées <span class="badge">{len(_rdv_rows)}</span></h2>
    <div class="alert-explain">
      Quand un prospect dit <b>lui-même</b> quand le rappeler, la relance part toute
      seule à cette date, en citant ses mots — rien à faire. <b>✕</b> pour l'annuler.
      Tu peux aussi en ajouter une à la main (une date donnée au téléphone, par exemple).
    </div>
    {"".join(_rdv_rows) or _rdv_vide}
    {_rdv_add}
    {_bump_health}
  </div>"""

    # LECONS APPRISES, ET DE QUOI LES ANNULER (Rudy 24/11). Un clic par erreur
    # sur « pas une alerte » enseigne au classifieur qu'une vraie piste est un
    # refus. Sans cette liste, l'erreur etait invisible et definitive.
    try:
        _lecs = kvstore.lecons(30) if kvstore.kv_available() else []
    except Exception:  # noqa: BLE001
        _lecs = []
    if not isinstance(_lecs, list):
        _lecs = []
    _lec_rows = []
    for _l in _lecs:
        _lem = html.escape(str(_l.get("from") or ""))
        _refus = str(_l.get("intent") or "") == "not_interested_polite"
        _lcol = "#b45309" if _refus else "#15803d"
        _llbl = "appris : refus" if _refus else "appris : à remonter"
        _lec_rows.append(
            '<div class="sent-row">'
            + f'<span class="sent-when">{html.escape(_time_fr(str(_l.get("at") or "")))}</span>'
            + f'<span class="sent-pill" style="color:{_lcol};border:1px solid {_lcol}40">{_llbl}</span>'
            + f'<span class="sent-email">{_lem or "(adresse inconnue)"}</span>'
            + f'<span class="sent-when" style="flex:1">{html.escape(str(_l.get("extrait") or "")[:160])}</span>'
            + (f'<form method="POST" action="/{keyparam}" style="display:inline" onsubmit="{_JS_OFF}">'
               + '<input type="hidden" name="action" value="drop_lecon">'
               + f'<input type="hidden" name="email" value="{_lem}">'
               + '<button type="submit" class="lecon-btn" '
               + 'title="Clic par erreur : efface cette leçon et rouvre l\'alerte de ce prospect">'
               + '↩ annuler</button></form>' if _lem else '')
            + '</div>'
        )
    lecons_details = ("" if not _lec_rows else f"""
  <details>
    <summary>🎓 Leçons apprises<span class="hint">{len(_lec_rows)} corrections cliquées — annulables</span></summary>
    <div class="card">
      <div class="alert-explain">
        Chaque clic sur 🎓 enseigne au bot comment trier ce genre de réponse.
        <b>↩ annuler</b> efface la leçon et rouvre l'alerte du prospect, si tu as cliqué par erreur.
      </div>
      {"".join(_lec_rows)}
    </div>
  </details>
""")

    # === SECTION CLIENTS (multi-comptes) ===
    def _client_form(c: dict | None) -> str:
        c = c or {}
        cid = str(c.get("id") or "")
        is_new = not cid
        name = html.escape(str(c.get("name") or ""))
        cemail = html.escape(str(c.get("contact_email") or ""))
        desc = html.escape(str(c.get("description") or ""))
        mbx = html.escape("\n".join(c.get("mailboxes") or []))
        cps = html.escape("\n".join(str(x) for x in (c.get("campaigns") or [])))
        tone = html.escape(str(c.get("tone") or ""))
        link = html.escape(str(c.get("link") or ""))
        guidelines = html.escape(str(c.get("guidelines") or ""))
        examples = html.escape(str(c.get("examples") or ""))
        offer = html.escape(str(c.get("offer_context") or ""))
        sig = html.escape(str(c.get("signature") or ""))
        is_def = bool(c.get("is_default"))
        title = (
            f'➕ Nouveau client' if is_new
            else f'👤 {name or cid}'
            + (' <span class="cdefault">MOI</span>' if is_def else '')
        )
        # IMPORTANT : l'action est portée par le BOUTON cliqué (name=action), pas
        # par un champ caché — le navigateur n'envoie que le submit activé, donc
        # Enregistrer et Supprimer ne se marchent pas dessus.
        _del_confirm = (
            f"Supprimer definitivement le compte « {str(c.get('name') or cid)} » ? "
            "Cette action est irreversible."
        )
        del_btn = "" if is_new else (
            f'<button type="submit" name="action" value="delete_client" class="cdel" '
            f'onclick="return confirm({_js(_del_confirm)})">🗑 Supprimer ce compte</button>'
        )
        # Bloc "réponses" : pour le compte MOI, note qu'il est optionnel (voix déjà
        # configurée). Pour un client tiers, ces champs pilotent la réponse.
        _resp_note = (
            '<div class="fhint" style="margin:2px 0 8px">Ton compte utilise déjà ta configuration existante — '
            'ces champs sont <b>optionnels</b> (les remplir surchargerait ta voix actuelle).</div>'
            if is_def else
            '<div class="fhint" style="margin:2px 0 8px">C\'est ici que tu apprends au bot à répondre <b>au nom de ce client</b> '
            '(refus polis, objections). Plus tu remplis, meilleures sont les réponses.</div>'
        )
        return f"""
      <div class="client-block">
        <h3>{title}</h3>
        <form method="POST" action="/{keyparam}" onsubmit="return true;">
          <input type="hidden" name="client_id" value="{html.escape(cid)}">
          <div class="client-grid">
            <div class="client-field"><label>Nom du client</label>
              <input type="text" name="name" value="{name}" placeholder="Ex. Cabinet Durand" required></div>
            <div class="client-field"><label>Email du client <span class="fhint">(pour « Mettre en relation »)</span></label>
              <input type="email" name="contact_email" value="{cemail}" placeholder="contact@client.com"></div>
            <div class="client-field full"><label>Offre — ce qu'il vend <span class="fhint">(sert au tri quand aucune adresse ne matche, ET à ancrer la réponse)</span></label>
              <textarea name="description" rows="2" placeholder="Ex. Cabinet d'expertise comptable pour TPE/PME">{desc}</textarea></div>
            <div class="client-field"><label>Adresses d'envoi <span class="fhint">(une par ligne — quelques exemples suffisent)</span></label>
              <textarea name="mailboxes" rows="3" placeholder="contact@client.com&#10;pro@client.com">{mbx}</textarea></div>
            <div class="client-field"><label>Campagnes <span class="fhint">(ids, une par ligne — optionnel)</span></label>
              <textarea name="campaigns" rows="3" placeholder="98002&#10;55501">{cps}</textarea></div>
          </div>
          <div class="client-subhead">✍️ Comment répondre pour ce client</div>
          {_resp_note}
          <div class="client-grid">
            <div class="client-field"><label>Ton & style <span class="fhint">(vouvoiement/tutoiement, chaleureux/direct, emojis…)</span></label>
              <textarea name="tone" rows="2" placeholder="Ex. Vouvoiement, pro et chaleureux, phrases courtes, sans emoji">{tone}</textarea></div>
            <div class="client-field"><label>Lien / ressource à proposer <span class="fhint">(glissé en fin de réponse si pertinent)</span></label>
              <textarea name="link" rows="2" placeholder="Ex. https://cabinet-durand.fr/guide-tpe">{link}</textarea></div>
            <div class="client-field full"><label>À respecter / à éviter <span class="fhint">(garde-fous)</span></label>
              <textarea name="guidelines" rows="2" placeholder="Ex. Ne jamais donner de prix. Ne rien promettre. Ne pas proposer de rendez-vous (Rudy s'en charge).">{guidelines}</textarea></div>
            <div class="client-field full"><label>Exemples de réponses <span class="fhint">(le plus efficace — le bot copie le ton, pas le texte)</span></label>
              <textarea name="examples" rows="3" placeholder="Colle 1-2 vraies réponses type déjà écrites pour ce client">{examples}</textarea></div>
            <div class="client-field full"><label>Signature exacte <span class="fhint">(optionnel)</span></label>
              <textarea name="signature" rows="2" placeholder="Ex. L'équipe Durand&#10;01 23 45 67 89">{sig}</textarea></div>
            <div class="client-field full"><label>Instructions libres <span class="fhint">(optionnel — tout ce qui ne rentre pas ailleurs)</span></label>
              <textarea name="offer_context" rows="2" placeholder="Notes additionnelles pour l'IA">{offer}</textarea></div>
          </div>
          <div class="client-actions">
            <label class="client-check"><input type="checkbox" name="is_default" value="1" {'checked' if is_def else ''}> C'est mon compte (client par défaut)</label>
            <button class="btn-save" type="submit" name="action" value="save_client">{'Créer' if is_new else 'Enregistrer'}</button>
            {del_btn}
          </div>
        </form>
      </div>"""

    clients_blocks = "".join(_client_form(c) for c in clients_all)
    clients_section_html = clients_blocks + _client_form(None)

    # SWITCHER DE COMPTE en haut de page (seulement si 2+ comptes paramétrés).
    account_switcher_html = ""
    if len(clients_all) >= 2:
        def _acc_link(cid: str, label: str, active: bool) -> str:
            if cid:
                sep = "&" if keyparam else "?"
                href = f"/{keyparam}{sep}client={urllib.parse.quote(cid)}"
            else:
                href = f"/{keyparam}" or "/"
            cls = "acc-tab acc-tab-on" if active else "acc-tab"
            return f'<a class="{cls}" href="{href}">{html.escape(label)}</a>'
        _tabs = [_acc_link("", "Tous les comptes", sel_client is None)]
        for _c in clients_all:
            _cid = str(_c.get("id") or "")
            _lbl = str(_c.get("name") or _cid) + (" (moi)" if _c.get("is_default") else "")
            _tabs.append(_acc_link(_cid, _lbl, sel_client == _cid))
        # Cles d'espace detectees (ids uniquement — JAMAIS la valeur des cles).
        # Sert a confirmer d'un coup d'oeil qu'une variable ajoutee dans Vercel
        # est bien vue par l'app, et a reperer un suffixe qui ne correspond a
        # aucun compte (donc inexploitable par le bot).
        _ws_note = ""
        try:
            from src.manyreach import workspace_api_keys
            _ws = workspace_api_keys()
        except Exception:  # noqa: BLE001
            _ws = {}
        if _ws:
            _bits = []
            for _sfx in sorted(_ws):
                if _sfx in clients_by_id:
                    _nm = html.escape(str(clients_by_id[_sfx].get("name") or _sfx))
                    _bits.append('<span style="color:#2e7d52">OK ' + _nm + "</span>")
                else:
                    _tip = ("Aucun compte ne porte cet id : renomme la variable "
                            "Vercel MANYREACH_API_KEY_<ID> ou le compte.")
                    _bits.append(
                        '<span style="color:#b07a2b" title="' + html.escape(_tip)
                        + '">! ' + html.escape(_sfx) + " (aucun compte)</span>"
                    )
            # Dernier passage sur les espaces : rend visible un echec silencieux.
            _last = ""
            try:
                import json as _json
                _raw = kvstore.get_spaces_last_run() if kvstore.kv_available() else None
                if _raw:
                    _d = _json.loads(_raw)
                    _when = _time_fr(_d.get("at")) if _d.get("at") else "?"
                    if _d.get("note"):
                        _det = html.escape(str(_d["note"]))
                    else:
                        _det = html.escape(", ".join(
                            f"{k} : {v}" for k, v in (_d.get("spaces") or {}).items()
                        )) or "aucun"
                    _col = "#8c8678" if _d.get("ok", True) else "#c0392b"
                    _last = (f' — dernier passage {html.escape(_when)} '
                             f'<span style="color:{_col}">({_det})</span>')
            except Exception:  # noqa: BLE001
                _last = ""
            _ws_note = (
                '<div style="font-size:11.5px;color:#8c8678;margin-top:6px">'
                "Cles d'espace detectees : " + " · ".join(_bits) + _last + "</div>"
            )
        account_switcher_html = (
            '<div class="acc-switch"><span class="acc-switch-lbl">Compte&nbsp;:</span>'
            + "".join(_tabs) + "</div>" + _ws_note
        )

    # Bloc perf 30 jours (dédupliqué par prospect)
    stats_html = f"""
    <div class="kpi-caption">Performance · 30 derniers jours</div>
    <div class="kpi-grid">
      <div class="kpi"><div class="kpi-v">{perf['received']}</div><div class="kpi-l"><span class="kdot" style="background:#8c8678"></span>Réponses reçues</div></div>
      <div class="kpi"><div class="kpi-v">{perf['positive']}</div><div class="kpi-l"><span class="kdot" style="background:#2e7d52"></span>Réponses positives</div></div>
      <div class="kpi"><div class="kpi-v">{perf['negative']}</div><div class="kpi-l"><span class="kdot" style="background:#d4493f"></span>Réponses négatives</div></div>
      <div class="kpi"><div class="kpi-v">{perf['meetings']}</div><div class="kpi-l"><span class="kdot" style="background:#3b6fd4"></span>Rendez-vous bookés</div></div>
    </div>"""

    return f"""<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ManyReach Bot</title>
<style>
 *{{box-sizing:border-box;margin:0;padding:0}}
 body{{font-family:-apple-system,'Inter','Segoe UI',Roboto,sans-serif;background:#f7f4ee;color:#2b2823;font-size:14px;line-height:1.5;-webkit-font-smoothing:antialiased}}
 a{{color:#3b6fd4;text-decoration:none}}
 a:hover{{text-decoration:underline}}
 .wrap{{max-width:960px;margin:0 auto;padding:22px 20px 50px}}

 /* HEADER */
 .header{{display:flex;align-items:flex-start;justify-content:space-between;margin-bottom:16px;flex-wrap:wrap;gap:12px}}
 .header h1{{font-size:19px;font-weight:700;letter-spacing:-.01em;display:flex;align-items:center;gap:10px}}
 .header h1 .dot{{display:inline-block;width:9px;height:9px;border-radius:50%;background:{status_color};vertical-align:middle;box-shadow:0 0 0 3px {status_color}26}}
 .status-pill{{font-size:10.5px;font-weight:700;letter-spacing:.06em;padding:4px 10px;border-radius:20px}}
 .status-pill.on{{color:#2e7d52;background:#e6f0e9;border:1px solid #c2ddcc}}
 .status-pill.off{{color:#d4493f;background:#fbeae8;border:1px solid #f0cbc6}}
 .header .status{{font-size:12.5px;color:#8c8678;text-align:right;line-height:1.7}}
 .fresh-ok{{color:#2e7d52;font-weight:600}}
 .fresh-warn{{color:#b07a2b;font-weight:600}}
 .fresh-ko{{color:#c0392b;font-weight:600}}

 /* CARDS */
 .card{{background:#fff;border-radius:14px;padding:16px 18px;margin-bottom:14px;border:1px solid #ebe6dc;box-shadow:0 1px 2px rgba(60,50,30,.03)}}
 .card h2{{font-size:12px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:#8c8678;margin-bottom:12px;display:flex;align-items:center;gap:9px}}
 .card h2 .badge{{background:#2b2823;color:#fff;font-size:11px;min-width:20px;height:20px;padding:0 6px;border-radius:20px;font-weight:700;letter-spacing:0;display:inline-flex;align-items:center;justify-content:center}}
 .card.alerts{{background:#fdf6e9;border:1px solid #f0e2c2}}
 .card.alerts h2{{color:#a07520}}
 .card.alerts h2 .badge{{background:#c98a2b}}
 .card.errors{{background:#fcefed;border:1px solid #f2cdc8}}
 .card.errors h2{{color:#b03a30}}
 .card.errors h2 .badge{{background:#d4493f}}

 /* KPI GRID */
 .kpi-caption{{font-size:11px;font-weight:600;letter-spacing:.06em;text-transform:uppercase;color:#a39c8c;margin-bottom:10px}}
 .kpi-grid{{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:14px}}
 @media (max-width:640px){{.kpi-grid{{grid-template-columns:repeat(2,1fr)}}}}
 .kpi{{background:#fff;border-radius:12px;padding:16px 14px;border:1px solid #ebe6dc;box-shadow:0 1px 2px rgba(60,50,30,.03);text-align:center}}
 .kpi-v{{font-family:Georgia,'Times New Roman',serif;font-size:34px;font-weight:600;color:#b3742f;line-height:1;letter-spacing:-.01em}}
 .kpi-l{{font-size:10.5px;color:#8c8678;margin-top:9px;font-weight:600;letter-spacing:.05em;text-transform:uppercase;display:flex;align-items:center;justify-content:center;gap:6px}}
 .kdot{{display:inline-block;width:6px;height:6px;border-radius:50%}}

 /* ALERTS */
 .alert-row{{background:#fff;border:1px solid #efe7d3;border-radius:10px;padding:9px 12px;margin-top:8px}}
 .alert-head{{display:flex;align-items:center;gap:7px;margin-bottom:6px;flex-wrap:wrap}}
 .alert-head form{{margin:0}}
 .alert-actions{{display:grid;grid-template-columns:minmax(0,1.3fr) minmax(0,1.4fr) minmax(0,1.3fr) minmax(0,1.2fr) minmax(0,1.4fr) minmax(0,1.2fr) 26px;gap:6px;align-items:center;max-width:980px;margin-bottom:7px}}
 .alert-actions .act{{min-width:0;display:flex;gap:4px}}
 .alert-actions .act form{{margin:0;display:flex!important;flex:1;min-width:0}}
 .alert-actions .act-conv .alert-mr-sec{{flex:0 0 30px;padding:0}}
 .alert-when+.alert-when{{margin-left:0}}
 .alert-actions .alert-mr,.alert-actions .lecon-btn{{flex:1;min-width:0;height:26px;box-sizing:border-box;display:flex;align-items:center;justify-content:center;gap:4px;padding:0 6px;border-radius:7px;font-size:11.5px;font-weight:700;font-family:inherit;line-height:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;cursor:pointer}}
 .alert-actions .act-x{{justify-content:flex-end}}
 .alert-actions .act-x form{{flex:0 0 auto}}
 @media (max-width:720px){{.alert-actions{{grid-template-columns:repeat(3,minmax(0,1fr))}}.alert-actions .act-x{{grid-column:1/-1}}}}
 .alert-mr-maq{{background:#fff7ed;color:#c2410c;border:1px solid #fdba74}}
 .alert-mr-maq:hover{{background:#ffedd5}}
 .fil-sort{{transition:opacity .18s,transform .18s}}
 #majBandeau{{position:fixed;top:10px;left:50%;transform:translateX(-50%);z-index:50;display:none;background:#26231e;color:#fff;border-radius:999px;padding:9px 18px;font-size:13px;font-weight:700;box-shadow:0 6px 24px rgba(0,0,0,.25);cursor:pointer;border:0}}
 #majBandeau.vu{{display:block}}
 #majEtat{{position:fixed;right:10px;bottom:8px;z-index:40;font-size:10.5px;color:#a39c8c;background:rgba(255,255,255,.85);border:1px solid #eee4d0;border-radius:8px;padding:3px 8px}}
 #majEtat.ko{{color:#b45309;border-color:#f0c9a0}}
 .fil-sort.part{{opacity:0;transform:translateX(12px)}}
 .alert-intent{{font-size:10.5px;font-weight:700;padding:2px 8px;border-radius:6px;white-space:nowrap}}
 .alert-email{{font-weight:700;color:#2b2823;font-size:13px}}
 .alert-orphan{{font-size:10px;font-weight:600;color:#a07520;background:#faefd6;border:1px solid #f0e2c2;padding:1px 6px;border-radius:6px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace}}
 .alert-sender{{font-size:10px;font-weight:500;color:#8c8678;background:#f3f0e9;border:1px solid #e7e1d5;padding:1px 6px;border-radius:6px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;max-width:170px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
 .alert-reply{{margin-top:7px}}
 .alert-reply summary{{font-size:11.5px;font-weight:600;color:#3b6fd4;cursor:pointer;list-style:none;display:inline-block;padding:1px 0}}
 .alert-reply summary::-webkit-details-marker{{display:none}}
 .alert-reply[open] summary{{margin-bottom:8px}}
 .alert-reply textarea{{width:100%;box-sizing:border-box;border:1px solid #e0d9cb;border-radius:9px;padding:10px 12px;font-size:13px;font-family:inherit;color:#2b2823;background:#fff;resize:vertical;line-height:1.5}}
 .alert-reply textarea:focus{{outline:none;border-color:#3b6fd4}}
 .alert-reply-actions{{display:flex;align-items:center;gap:12px;margin-top:8px}}
 .alert-reply-hint{{font-size:11px;color:#8c8678;margin-right:auto;line-height:1.4}}
 .alert-when{{color:#a39c8c;font-size:11px;margin-left:auto;font-variant-numeric:tabular-nums;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;white-space:nowrap}}
 .alert-msg{{color:#5c574c;font-size:13px;line-height:1.5;max-height:240px;overflow-y:auto;word-break:break-word}}
 .alert-mr{{font-size:10.5px;font-weight:700;color:#3b6fd4;background:#edf2fc;padding:2px 8px;border-radius:6px;text-decoration:none;border:1px solid #cfdcf6;transition:all .12s}}
 .alert-mr:hover{{background:#3b6fd4;color:#fff;text-decoration:none;border-color:#3b6fd4}}
 .alert-mr-sec{{color:#8c8678;background:#f3f0e9;border-color:#e7e1d5}}
 .alert-mr-sec:hover{{background:#8c8678;color:#fff;border-color:#8c8678}}
 .alert-mr-ai{{color:#6d4aff;background:#f0ecff;border-color:#d9cefb;cursor:pointer}}
 .alert-mr-ai:hover{{background:#6d4aff;color:#fff;border-color:#6d4aff;opacity:1}}
 .alert-mr-ni{{color:#b45309;background:#fef3e2;border-color:#f5d9a8;cursor:pointer}}
 .alert-mr-ni:hover{{background:#b45309;color:#fff;border-color:#b45309}}
 .alert-mr-unsub{{color:#b91c1c;background:#fdecec;border-color:#f3c2c2;cursor:pointer}}
 .alert-mr-unsub:hover{{background:#b91c1c;color:#fff;border-color:#b91c1c}}
 .alert-client{{font-size:10px;font-weight:700;color:#0d7a5f;background:#e3f4ee;border:1px solid #bfe6da;padding:1px 7px;border-radius:6px;white-space:nowrap}}
 .alert-mr-mer{{color:#0d7a5f;background:#e3f4ee;border-color:#bfe6da;cursor:pointer}}
 .alert-mr-mer:hover{{background:#0d7a5f;color:#fff;border-color:#0d7a5f;opacity:1}}
 .handoff{{margin-top:8px}}
 .handoff-sum{{font-size:11.5px;font-weight:600;color:#0d7a5f;cursor:pointer;list-style:none;padding:2px 0}}
 .handoff-sum::-webkit-details-marker{{display:none}}
 .handoff[open] .handoff-sum{{margin-bottom:8px}}
 .handoff-to{{font-size:11.5px;color:#5c574c;margin-bottom:8px}}
 .handoff-setto{{display:flex;align-items:center;gap:6px;flex-wrap:wrap}}
 .handoff-email{{font-size:11.5px;padding:3px 8px;border:1px solid #e0d9cb;border-radius:6px;font-family:inherit;min-width:220px}}
 .handoff-render{{background:#fff;border:1px solid #e7ddc4;border-radius:10px;padding:6px;overflow-x:auto}}
 .handoff-actions{{display:flex;align-items:center;gap:12px;margin-top:10px;flex-wrap:wrap}}
 .handoff-hint{{font-size:11px;color:#8c8678}}
 .alert-mr-triage{{color:#a07520;background:#faefd6;border-color:#f0e2c2;cursor:pointer}}
 .alert-mr-triage:hover{{background:#a07520;color:#fff;border-color:#a07520;opacity:1}}
 .alert-triage-sel{{font-size:11px;padding:2px 6px;border:1px solid #e0d9cb;border-radius:6px;background:#fff;color:#2b2823;font-family:inherit;max-width:150px}}
 /* CLIENTS */
 .client-block{{border:1px solid #ebe6dc;border-radius:11px;padding:14px;margin-bottom:12px;background:#fcfbf8}}
 .client-block h3{{font-size:13px;font-weight:700;color:#2b2823;margin-bottom:10px;display:flex;align-items:center;gap:8px}}
 .client-block .cdefault{{font-size:9.5px;font-weight:700;color:#0d7a5f;background:#e3f4ee;border:1px solid #bfe6da;padding:1px 6px;border-radius:5px;letter-spacing:.04em}}
 .client-grid{{display:grid;grid-template-columns:1fr 1fr;gap:10px}}
 @media (max-width:640px){{.client-grid{{grid-template-columns:1fr}}}}
 .client-field{{display:flex;flex-direction:column;gap:4px}}
 .client-field.full{{grid-column:1 / -1}}
 .client-field label{{font-size:10.5px;color:#8c8678;font-weight:600;text-transform:uppercase;letter-spacing:.04em}}
 .client-field .fhint{{font-size:10.5px;color:#b8b1a2;font-weight:400;text-transform:none;letter-spacing:0}}
 .client-field input[type=text],.client-field input[type=email],.client-field textarea{{width:100%;box-sizing:border-box;padding:8px 10px;border:1px solid #e0d9cb;border-radius:8px;font-size:12.5px;font-family:inherit;background:#fff;color:#2b2823;resize:vertical}}
 .client-field textarea{{line-height:1.5}}
 .client-actions{{display:flex;gap:8px;align-items:center;margin-top:10px}}
 /* REPORTING MENSUEL */
 .report-card{{background:#f3f9f6;border:1px solid #cfe8dd}}
 .report-card h2{{color:#0d7a5f}}
 .report-when{{font-size:10.5px;font-weight:600;color:#6a9c8c;text-transform:none;letter-spacing:0;margin-left:2px}}
 .report-render{{width:100%;box-sizing:border-box;border:1px solid #cfe8dd;border-radius:10px;padding:18px 20px;background:#fff;overflow-x:auto}}
 .report-tips{{margin-top:14px;background:#fdf6e9;border:1px solid #f0e2c2;border-radius:10px;padding:12px 16px}}
 .report-tips-h{{font-size:12.5px;font-weight:700;color:#a07520;display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:4px}}
 .report-tips-tag{{font-size:9.5px;font-weight:700;letter-spacing:.04em;text-transform:uppercase;color:#a07520;background:#faefd6;border:1px solid #f0e2c2;padding:1px 7px;border-radius:20px}}
 .report-tips-ul{{margin:4px 0 0;padding-left:20px;font-size:13px;line-height:1.5;color:#5c4a1e}}
 .report-render h3{{font-weight:700}}
 .report-render table{{max-width:100%}}
 .report-actions{{display:flex;align-items:center;gap:12px;margin-top:10px}}
 .report-hint{{font-size:11.5px;color:#6a9c8c}}
 .report-sel{{padding:9px 10px;border:1px solid #e0d9cb;border-radius:9px;font-size:13px;font-family:inherit;background:#fff;color:#2b2823;min-width:0}}
 .report-row{{display:flex;align-items:center;gap:16px;flex-wrap:wrap;padding:14px 16px 0;margin-top:4px;border-top:1px solid #efe9dd}}
 .report-form{{display:flex;gap:8px;align-items:stretch;margin:0;flex:0 0 auto}}
 .report-form .report-sel{{flex:0 0 auto;max-width:220px}}
 .report-form button{{white-space:nowrap}}
 .report-row .action-help{{flex:1;min-width:200px}}
 /* ACCOUNT SWITCHER */
 .acc-switch{{display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:14px;background:#fff;border:1px solid #ebe6dc;border-radius:12px;padding:8px 12px}}
 .acc-switch-lbl{{font-size:11px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:#a39c8c;margin-right:2px}}
 .acc-tab{{font-size:12px;font-weight:600;color:#5c574c;background:#f3f0e9;border:1px solid #e7e1d5;padding:5px 12px;border-radius:20px;text-decoration:none;transition:all .12s}}
 .acc-tab:hover{{background:#e7e1d5;text-decoration:none}}
 .acc-tab-on{{background:#26231e;color:#fff;border-color:#26231e}}
 .acc-tab-on:hover{{background:#26231e;color:#fff}}
 .client-subhead{{font-size:11.5px;font-weight:700;color:#5c574c;margin:14px 0 2px;letter-spacing:.02em}}
 .client-actions .cdel{{margin-left:auto;background:#fff;color:#c0392b;border:1px solid #f0cbc6;font-size:11px;padding:7px 12px}}
 .client-actions .cdel:hover{{background:#c0392b;color:#fff;opacity:1}}
 .client-check{{display:flex;align-items:center;gap:6px;font-size:11.5px;color:#5c574c;font-weight:500}}
 .alert-dismiss{{background:transparent;border:1px solid #d8c79a;color:#a07520;width:24px;height:24px;border-radius:50%;padding:0;font-size:13px;font-weight:700;line-height:1;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;transition:all .12s}}
 .alert-dismiss:hover{{background:#d4493f;color:#fff;border-color:#d4493f;transform:scale(1.08)}}
 .lecon-btn{{background:#f6f1fb;border:1px solid #d9c8ef;color:#6b3fa0;height:24px;padding:0 9px;border-radius:12px;font-size:11.5px;font-weight:600;line-height:1;white-space:nowrap;cursor:pointer;display:inline-flex;align-items:center;gap:4px;transition:all .12s}}
 .lecon-btn:hover{{background:#6b3fa0;color:#fff;border-color:#6b3fa0}}
 .alert-explain{{font-size:12px;color:#6e5a2a;background:#faefd6;border:1px solid #f0e2c2;padding:9px 12px;border-radius:9px;margin-bottom:2px;line-height:1.5}}
 .alert-explain b{{color:#4a3c14}}
 .legdot{{display:inline-block;width:7px;height:7px;border-radius:50%;margin-right:3px;vertical-align:middle}}

 /* ACTIONS GRID — chaque cellule = bouton + description claire */
 .action-grid{{display:grid;grid-template-columns:repeat(3,1fr);gap:14px;margin-bottom:4px}}
 @media (max-width:900px){{.action-grid{{grid-template-columns:1fr 1fr}}}}
 @media (max-width:600px){{.action-grid{{grid-template-columns:1fr}}}}
 .diag-banner{{margin-bottom:14px;padding:12px 14px;border-radius:9px;background:#edf2fc;color:#2c4a82;font-size:12.5px;font-weight:500;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;line-height:1.55;word-break:break-word;border:1px solid #cfdcf6}}
 .action-cell{{padding:16px;border-radius:12px;border:1px solid #ebe6dc;background:#fcfbf8;display:flex;flex-direction:column;gap:10px}}
 .action-cell form{{display:flex;gap:7px;align-items:stretch;margin:0}}
 .action-cell button{{flex:0 0 auto;white-space:nowrap}}
 .action-cell input[type=email]{{flex:1;min-width:0}}
 .action-cell .action-help{{font-size:12px;color:#8c8678;line-height:1.5}}
 .action-cell .action-help b{{color:#5c574c;font-weight:600}}
 .action-toggle-row{{display:flex;justify-content:flex-end;align-items:center;padding-top:16px;margin-top:16px;border-top:1px solid #efe9dd}}
 .action-toggle-row .toggle-help{{font-size:12px;color:#8c8678;margin-right:auto}}

 /* SENT FEED */
 .sent-row{{display:flex;align-items:center;gap:14px;padding:8px 0;border-bottom:1px solid #f1ece1;font-size:13px}}
 .sent-row:last-child{{border-bottom:0}}
 .sent-when{{color:#a39c8c;font-size:11.5px;font-variant-numeric:tabular-nums;min-width:90px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace}}
 .sent-pill{{font-size:11px;font-weight:600;padding:3px 11px;border-radius:20px;white-space:nowrap;background:#fff}}
 .sent-email{{color:#5c574c;flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
 .sent-tag{{font-size:10px;font-weight:700;letter-spacing:.02em;padding:2px 8px;border-radius:20px;white-space:nowrap}}
 .sent-yes{{color:#2e7d52;background:#e6f0e9;border:1px solid #c2ddcc}}
 .sent-no{{color:#a07520;background:#faefd6;border:1px solid #f0e2c2}}
 .sent-mr{{color:#3b6fd4;font-weight:700;text-decoration:none;padding:0 4px;font-size:13px}}
 .sent-mr:hover{{text-decoration:none;color:#26509e}}

 /* ERRORS */
 .error-row{{padding:11px 0;border-bottom:1px solid #f2cdc8}}
 .error-row:last-child{{border-bottom:0}}
 .error-head{{display:flex;gap:10px;font-size:12px;margin-bottom:5px}}
 .error-when{{color:#a14a40;font-variant-numeric:tabular-nums;font-family:ui-monospace,SFMono-Regular,Menlo,monospace}}
 .error-email{{color:#b03a30;font-weight:700}}
 .error-msg{{font-size:12px;color:#8a3a32;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;background:#fff;padding:7px 11px;border-radius:8px;border:1px solid #f2cdc8}}

 .empty-section{{color:#a39c8c;text-align:center;padding:20px;font-style:italic;font-size:13px}}

 /* BUTTONS & INPUTS */
 button,input[type=submit]{{cursor:pointer;border:0;border-radius:9px;padding:10px 16px;font-size:13px;font-weight:600;font-family:inherit;transition:all .15s}}
 button:hover{{opacity:.88}}
 button:disabled{{opacity:.5;cursor:wait}}
 .btn-primary{{background:#26231e;color:#fff}}
 a.btn-lien{{display:inline-flex;align-items:center;gap:6px;border-radius:9px;padding:10px 16px;font-size:13px;font-weight:600;text-decoration:none;white-space:nowrap}}
 a.btn-lien:hover{{opacity:.88;text-decoration:none}}
 .btn-outline{{background:#fff;color:#3b6fd4;border:1px solid #cfdcf6}}
 .btn-outline:hover{{background:#edf2fc;opacity:1}}
 .btn-toggle{{background:#e6f0e9;color:#2e7d52;border:1px solid #c2ddcc}}
 .btn-toggle:hover{{background:#d8e9de;opacity:1}}
 .btn-save{{background:#26231e;color:#fff}}
 input[type=email],input[type=number]{{padding:10px 12px;border:1px solid #e0d9cb;border-radius:9px;font-size:13px;font-family:inherit;background:#fff;color:#2b2823}}
 input[type=email]::placeholder{{color:#b8b1a2}}
 input[type=email]{{min-width:180px}}
 input[type=number]{{width:80px}}
 .fields{{display:flex;gap:14px;align-items:flex-end;flex-wrap:wrap}}
 .field label{{display:block;font-size:11px;color:#8c8678;margin-bottom:6px;text-transform:uppercase;letter-spacing:.04em;font-weight:600}}

 details summary{{cursor:pointer;font-size:13px;color:#8c8678;padding:8px 0;list-style:none;font-weight:600}}
 details summary .hint{{color:#b8b1a2;font-weight:400;margin-left:6px}}
 details summary::-webkit-details-marker{{display:none}}
 details summary:before{{content:"▸ ";margin-right:4px}}
 details[open] summary:before{{content:"▾ "}}
</style></head><body>
<div class="wrap">

  <div class="header">
    <h1><span class="dot"></span>ManyReach Bot <span class="status-pill {status_pill_cls}">{status_txt}</span></h1>
    <div class="status">Dernier passage : {html.escape(last_run_fr)}<br>{last_run_freshness}</div>
  </div>

  {account_switcher_html}

  {stats_html}

  <div class="card">
    <h2>⚡ Actions</h2>
    {diag_banner}
    <div class="action-grid">
      <div class="action-cell">
        <form method="POST" action="/{keyparam}"
              onsubmit="var b=this.querySelector('button'); b.disabled=true; b.innerHTML='⏳ En cours...'; return true;">
          <input type="hidden" name="action" value="run_now">
          <button class="btn-primary" type="submit">▶ Lancer maintenant</button>
        </form>
        <div class="action-help">Force le bot à <b>scanner les réponses</b> tout de suite, sans attendre le cron auto (qui tourne toutes les 5 min). Utile si tu veux le résultat <b>immédiatement</b>.</div>
      </div>
      <div class="action-cell">
        <form method="POST" action="/{keyparam}"
              onsubmit="var b=this.querySelector('button'); b.disabled=true; b.innerHTML='⏳ Espaces...'; return true;">
          <input type="hidden" name="action" value="run_spaces">
          <button class="btn-primary" type="submit">▶ Lancer les espaces</button>
        </form>
        <div class="action-help">Scanne les <b>espaces secondaires</b> (workspaces ManyReach), qui ont leur propre clé API et ne sont donc <b>pas</b> couverts par le bouton ci-contre.</div>
      </div>
      <div class="action-cell">
        <form method="POST" action="/{keyparam}"
              onsubmit="var b=this.querySelector('button'); b.disabled=true; b.innerHTML='⏳...'; return true;">
          <input type="hidden" name="action" value="run_email">
          <input type="email" name="only_email" placeholder="email@prospect.com" required>
          <button class="btn-primary" type="submit">Forcer</button>
        </form>
        <div class="action-help">Re-traite manuellement <b>UN prospect précis</b> (saisis son email). Utile si une réponse t'a échappé ou si tu veux re-essayer après un fix.</div>
      </div>
      <div class="action-cell">
        <form method="POST" action="/{keyparam}"
              onsubmit="var b=this.querySelector('button'); b.disabled=true; b.innerHTML='⏳ Diag...'; return true;">
          <input type="hidden" name="action" value="diagnose_prospect">
          <input type="email" name="only_email" placeholder="email@prospect.com" required>
          <button class="btn-outline" type="submit">Diagnostic</button>
        </form>
        <div class="action-help">Affiche en clair pourquoi le bot ignore un prospect (statut, idempotence, déjà traité…). Aucun envoi.</div>
      </div>
    </div>
    <div class="report-row">
      <form method="POST" action="/{keyparam}" class="report-form"
            onsubmit="var b=this.querySelector('button'); b.disabled=true; b.innerHTML='⏳ Génération...'; return true;">
        <input type="hidden" name="action" value="monthly_report">
        <select name="client_id" class="report-sel">{_report_opts}</select>
        <button class="btn-primary" type="submit">📊 Reporting mensuel</button>
      </form>
      <div class="action-help">Génère un <b>bilan du mois</b> pour le client choisi (chiffres + recommandations), prêt à <b>copier-coller dans un email</b>. Il s'affiche juste en dessous.</div>
    </div>
    <div class="report-row">
      <form method="POST" action="/{keyparam}" class="report-form"
            onsubmit="var b=this.querySelector('button'); b.disabled=true; b.innerHTML='⏳ Génération...'; return true;">
        <input type="hidden" name="action" value="handoff_report">
        <select name="client_id" class="report-sel">{_report_opts}</select>
        <button class="btn-primary" type="submit">🤝 Rapport mises en relation</button>
      </form>
      <div class="action-help">Compte rendu complet des <b>prospects transmis</b> au client choisi : synthèse en tête, puis le détail <b>mois par mois</b> (société, contact, campagne, conversation). Il s'affiche juste en dessous, avec un bouton <b>⬇ Télécharger le PDF</b>.</div>
    </div>
    <div class="report-row">
      <form method="POST" action="/{keyparam}" class="report-form"
            onsubmit="var b=this.querySelector('button'); b.disabled=true; b.innerHTML='⏳ Recherche...'; return true;">
        <input type="hidden" name="action" value="recover_alerts">
        <select name="client_id" class="report-sel">{_report_opts}</select>
        <button class="btn-outline" type="submit">🔎 Rattraper les alertes manquantes</button>
      </form>
      <form method="POST" action="/{keyparam}" class="report-form" style="margin-left:8px"
            onsubmit="var b=this.querySelector('button'); b.disabled=true; b.innerHTML='⏳ Réouverture...'; return true;">
        <input type="hidden" name="action" value="recover_alerts">
        <input type="hidden" name="mode" value="restore">
        <select name="client_id" class="report-sel">{_report_opts}</select>
        <button class="btn-outline" type="submit" title="Rouvrir les alertes masquées dont le prospect est encore une piste">↩ Rouvrir les masquées</button>
      </form>
      <div class="action-help">Relit les fiches ManyReach du compte choisi et <b>reconstruit les alertes qui ne sont jamais arrivées ici</b> (le bot avait classé la réponse en piste, mais l'alerte s'est perdue). Sans effet sur celles déjà présentes ou fermées d'un ✕.</div>
    </div>
    <div class="action-toggle-row">
      <div class="toggle-help">Stop / start du bot. En pause, il ne traite plus aucune réponse jusqu'à réactivation.</div>
      <form method="POST" action="/{keyparam}">
        <input type="hidden" name="action" value="toggle">
        <input type="hidden" name="enabled" value="{toggle_val}">
        <button class="btn-toggle" type="submit">{toggle_label}</button>
      </form>
    </div>
  </div>

  {report_card}

  <div class="card alerts">
    <h2>🔔 Alertes à traiter <span class="badge">{len(alerts)}</span></h2>
    <div class="alert-explain">
      <b>Réponses de prospects que le bot ne traite pas automatiquement</b> — il te les remonte ici pour que tu décides.<br>
      <span class="legdot" style="background:#16a34a"></span><b>Intéressé chaud</b> ·
      <span class="legdot" style="background:#65a30d"></span><b>Tiède</b> ·
      <span class="legdot" style="background:#0891b2"></span><b>Demande d'infos</b> ·
      <span class="legdot" style="background:#15803d"></span><b>Propose un RDV</b> ·
      <span class="legdot" style="background:#d97706"></span><b>« Plus tard »</b> ·
      <span class="legdot" style="background:#7c3aed"></span><b>Mauvaise personne</b><br>
      Clique <b>↗ Conversation</b> pour ouvrir la fiche du prospect et répondre · <b>✕</b> pour cacher une ligne une fois traitée.
    </div>
    {alerts_html}
    {_alert_health}
  </div>

  {challenges_card}

  <div class="card">
    <h2>✈ Envois automatiques récents <span class="badge">{len(sent_list)}</span></h2>
    <div class="alert-explain">Réponses <b>clairement négatives / pas intéressées</b> que le bot a traitées tout seul (réponse polie envoyée). Rien à faire — c'est ici pour ta visibilité.</div>
    {sent_html}
  </div>

  {attentes_card}

  {maquettes_card}

  {relances_card}

  {"<details style='margin-top:4px'><summary>Erreurs récentes<span class='hint'>" + str(len(error_list)) + " à vérifier</span></summary><div class='card errors'>" + errors_html + "</div></details>" if error_list else ""}

  <div style="text-align:right;font-size:11px;color:#94a3b8;margin-bottom:8px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace">
    Version : {html.escape((os.environ.get("VERCEL_GIT_COMMIT_SHA","local") or "local")[:7])}
    · branche {html.escape(os.environ.get("VERCEL_GIT_COMMIT_REF","-"))}
  </div>

  {lecons_details}
  <details>
    <summary>Comptes clients<span class="hint">tri auto des réponses, réponses par client, mise en relation</span></summary>
    <div class="card">
      <div class="alert-explain" style="margin-bottom:12px">
        Chaque client a ses <b>adresses d'envoi</b> (le bot trie les réponses dessus) et sa <b>façon de répondre aux négatifs</b>.
        Tu ne mets que <b>quelques exemples</b> : quand une adresse ou une campagne inconnue arrive, le bot devine le bon client
        et, s'il hésite, l'alerte passe <b>« à trier »</b> — tu choisis une fois, il retient. Le client <b>« MOI »</b> = ton compte actuel.
      </div>
      {clients_section_html}
    </div>
  </details>

  <details>
    <summary>Réglages avancés<span class="hint">horaires d'envoi, délai</span></summary>
    <div class="card">
      <form method="POST" action="/{keyparam}">
        <input type="hidden" name="action" value="save_settings">
        <div class="fields">
          <div class="field"><label>Début envoi (h)</label><input type="number" name="hour_start" value="{hours[0]}" min="0" max="23"></div>
          <div class="field"><label>Fin envoi (h)</label><input type="number" name="hour_end" value="{hours[1]}" min="0" max="23"></div>
          <div class="field"><label>Délai mini (min)</label><input type="number" name="min_age" value="{min_age}" min="0" max="240"></div>
          <input class="btn-save" type="submit" value="Enregistrer">
        </div>
      </form>
    </div>
  </details>

</div>

<!-- LA PAGE SE MET A JOUR TOUTE SEULE (Rudy 01/12 : « faut vraiment que ça
     fonctionne toujours »). Le tableau de bord ne se rechargeait jamais : un
     onglet ouvert a 13 h affichait encore a 20 h les alertes de 13 h, et dix-sept
     reponses arrivees entre-temps restaient invisibles. Chaque minute, la page
     demande au serveur combien de reponses sont remontees depuis son affichage.
     S'il y en a : elle se recharge si personne n'y touche (onglet en
     arriere-plan, ou une minute sans souris ni clavier), sinon elle affiche un
     bandeau a cliquer — jamais de rechargement pendant une saisie. -->
<button id="majBandeau" type="button"></button>
<div id="majEtat" title="La page vérifie chaque minute si de nouvelles réponses sont remontées"></div>
<script>
(function(){{
  var RENDU = '{_rendu_iso}';
  var debut = Date.now(), dernierGeste = Date.now(), dernierOk = Date.now(), nouvelles = 0;
  var bandeau = document.getElementById('majBandeau'), etat = document.getElementById('majEtat');
  var titre = document.title;
  ['mousemove','keydown','scroll','click','touchstart'].forEach(function(e){{
    window.addEventListener(e, function(){{ dernierGeste = Date.now(); }}, {{passive:true}});
  }});
  function enSaisie(){{
    var a = document.activeElement;
    if (a && /^(TEXTAREA|SELECT)$/.test(a.tagName)) return true;
    if (a && a.tagName === 'INPUT' && !/^(button|submit|hidden|checkbox|radio)$/.test(a.type)) return true;
    var t = document.querySelectorAll('textarea');
    for (var i = 0; i < t.length; i++) if ((t[i].value || '').trim()) return true;
    return false;
  }}
  function recharger(){{
    // Même clé que le script « rester où l'on était », plus bas (écrite en deux morceaux :
    // son test repère ce script-là par la première occurrence de la clé).
    try {{ sessionStorage.setItem('dash' + ':scroll', String(window.scrollY || 0)); }} catch (e) {{}}
    location.reload();
  }}
  function heure(ms){{ var d = new Date(ms); return ('0'+d.getHours()).slice(-2)+':'+('0'+d.getMinutes()).slice(-2); }}
  function afficher(){{
    var ko = Date.now() - dernierOk > 5 * 60000;
    etat.className = ko ? 'ko' : '';
    etat.textContent = ko ? '⚠ vérification impossible depuis ' + heure(dernierOk) + ' — recharge la page'
                          : 'page de ' + heure(debut) + ' · vérifiée à ' + heure(dernierOk);
    if (nouvelles > 0) {{
      bandeau.textContent = '🔔 ' + nouvelles + (nouvelles > 1 ? ' nouvelles réponses' : ' nouvelle réponse') + ' — afficher';
      bandeau.className = 'vu';
      document.title = '(' + nouvelles + ') ' + titre;
    }}
  }}
  bandeau.addEventListener('click', recharger);
  function verifier(){{
    if (!window.fetch) return;
    var sep = location.search ? '&' : '?';
    fetch(location.pathname + location.search + sep + 'etat=1&depuis=' + encodeURIComponent(RENDU), {{cache:'no-store'}})
      .then(function(r){{ if (!r.ok) throw new Error(r.status); return r.json(); }})
      .then(function(j){{
        dernierOk = Date.now();
        nouvelles = j.nouvelles || 0;
        afficher();
        var inactif = document.hidden || Date.now() - dernierGeste > 60000;
        var vieille = Date.now() - debut > 20 * 60000;
        if ((nouvelles > 0 || vieille) && inactif && !enSaisie()) recharger();
      }})
      .catch(function(){{ afficher(); }});
  }}
  afficher();
  setInterval(verifier, 60000);
  document.addEventListener('visibilitychange', function(){{ if (!document.hidden) verifier(); }});
}})();
</script>

<!-- CLICS INSTANTANES (Rudy 30/11). Fermer une alerte, demander une maquette,
     annuler une relance : la ligne disparait tout de suite, le serveur est
     prevenu en arriere-plan. En cas d'echec, on recharge : rien n'est perdu. -->
<script>
(function(){{
  var RAPIDES = {{dismiss_alert:1, statut_prospect:1, demande_maquette:1, annuler_maquette:1, drop_relance:1}};
  document.addEventListener('submit', function(ev){{
    var f = ev.target;
    if (!f || !f.querySelector) return;
    var a = f.querySelector('input[name=action]');
    if (!a || !RAPIDES[a.value] || ev.defaultPrevented) return;
    var ligne = f.closest('.alert-row, .error-row, .sent-row');
    if (!ligne || !window.fetch || !window.URLSearchParams) return;
    ev.preventDefault();
    var corps = new URLSearchParams(new FormData(f));
    corps.set('_ajax', '1');
    ligne.classList.add('fil-sort', 'part');
    setTimeout(function(){{ if (ligne.parentNode) ligne.parentNode.removeChild(ligne); }}, 200);
    fetch(f.getAttribute('action') || location.pathname + location.search, {{
      method: 'POST', body: corps,
      headers: {{'Content-Type': 'application/x-www-form-urlencoded'}}
    }}).then(function(r){{
      if (!r.ok) throw new Error(r.status);
    }}).catch(function(){{
      alert("Le serveur n'a pas pris le clic : la page va se recharger.");
      location.reload();
    }});
  }});
  // VALIDER = TRAITE (Rudy 17/12) : la page de l'antispam s'ouvre dans un
  // nouvel onglet, et la ligne quitte la liste aussitot, comme avec ✕.
  document.addEventListener('click', function(ev){{
    var lien = ev.target && ev.target.closest ? ev.target.closest('a.val-go') : null;
    if (!lien) return;
    var ligne = lien.closest('.sent-row');
    var f = ligne && ligne.querySelector('form input[name=action][value=dismiss_alert]');
    f = f && f.form;
    if (!f) return;
    setTimeout(function(){{
      if (f.requestSubmit) f.requestSubmit();
      else {{ var b = f.querySelector('button'); if (b) b.click(); }}
    }}, 0);
  }});
}})();
</script>

<!-- RESTER OU L'ON ETAIT (Rudy 16/11). Chaque bouton POSTe puis le serveur
     renvoie un 303 vers le dashboard : le navigateur recharge, donc revient
     tout en haut. Sur une page d'alertes qui fait plusieurs ecrans, on perd
     sa place a chaque clic. On memorise la hauteur AVANT l'envoi et on la
     remet apres. Tout est sous try/catch : si sessionStorage est refuse
     (navigation privee), la page se comporte comme avant. -->
<script>
(function(){{
  var K = 'dash:scroll';
  function lire(k){{ try {{ return sessionStorage.getItem(k); }} catch (e) {{ return null; }} }}
  function ecrire(k, v){{ try {{ sessionStorage.setItem(k, v); }} catch (e) {{}} }}
  function oublier(k){{ try {{ sessionStorage.removeItem(k); }} catch (e) {{}} }}

  // Avant tout envoi de formulaire (capture : meme si le bouton se desactive).
  document.addEventListener('submit', function(){{
    ecrire(K, String(window.scrollY || window.pageYOffset || 0));
  }}, true);

  var y = lire(K);
  if (y !== null) {{
    oublier(K);
    var n = parseInt(y, 10);
    if (!isNaN(n) && n > 0) {{
      // Une ligne traitee disparait : la page raccourcit. On borne, sinon le
      // navigateur ignore la consigne et nous laisse en haut.
      var remettre = function(){{
        var max = Math.max(0, document.body.scrollHeight - window.innerHeight);
        window.scrollTo(0, Math.min(n, max));
      }};
      remettre();
      window.addEventListener('load', remettre);
    }}
  }}
}})();
</script>
</body></html>"""


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if not _check_key(query):
            self._send(403, "Accès refusé (clé manquante : ajoute ?key=... à l'URL)")
            return
        if not kvstore.kv_available():
            self._send(200, "<h2>KV non configurée</h2><p>Connecte une base Vercel KV au projet (voir DEPLOY-VERCEL.md).</p>", html_=True)
            return
        if query.get("etat"):
            self._etat((query.get("depuis", [""])[0] or "").strip())
            return
        _pdf_cid = (query.get("rapport_pdf", [None])[0] or "").strip()
        if _pdf_cid:
            self._rapport_pdf(_pdf_cid)
            return
        _cf = query.get("client", [None])[0]
        self._send(200, _render(client_filter=_cf), html_=True)

    def _etat(self, depuis: str):
        """Réponses remontées depuis l'instant `depuis` (ISO). Lecture légère :
        la page l'interroge chaque minute pour savoir si elle est périmée."""
        nouvelles, dernier = 0, ""
        try:
            raw = kvstore._cmd("LRANGE", kvstore.ALERTS_KEY, "0", "39")
            vus = set()
            for item in raw if isinstance(raw, list) else []:
                try:
                    a = json.loads(item)
                except (json.JSONDecodeError, TypeError):
                    continue
                at = str(a.get("at") or "")
                cle = f"{at}|{(a.get('from') or '').lower()}"
                if not at or cle in vus:
                    continue
                vus.add(cle)
                dernier = max(dernier, at)
                if depuis and at > depuis:
                    nouvelles += 1
        except Exception:  # noqa: BLE001
            pass
        corps = json.dumps({"nouvelles": nouvelles, "dernier": dernier}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(corps)

    def _rapport_pdf(self, cid: str):
        """Rapport des mises en relation d'un compte, en fichier PDF téléchargé."""
        try:
            from src import rapport_pdf
            clients = kvstore.get_clients() or []
            client = next((c for c in clients if str(c.get("id") or "") == cid), None)
            if client is None:
                self._send(404, "Compte inconnu : rapport non généré.")
                return
            recs = [r for r in (kvstore.handoff_records() or [])
                    if str(r.get("client_id") or "") == cid]
            data = rapport_pdf.pdf_mises_en_relation(client, recs)
            nom = rapport_pdf.nom_fichier(client)
        except Exception as e:  # noqa: BLE001
            self._send(500, f"Le PDF n'a pas pu être généré : {str(e)[:300]}")
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/pdf")
        self.send_header("Content-Disposition", f'attachment; filename="{nom}"')
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if not _check_key(query):
            self._send(403, "Accès refusé")
            return
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length).decode("utf-8")
        form = {k: v[0] for k, v in urllib.parse.parse_qs(body).items()}
        action = form.get("action")
        _post_client = None  # compte à conserver dans la vue après le POST
        _ajax_echec = False  # clic rapide refusé : la page recharge au lieu de cacher la fiche
        if action == "toggle":
            kvstore.set_enabled(form.get("enabled") == "1")
        elif action == "dismiss_alert":
            alert_id = (form.get("alert_id") or "").strip()
            if alert_id:
                kvstore.dismiss_alert(alert_id)
        elif action == "statut_prospect":
            # NOT INTERESTED / UNSUBSCRIBE (Rudy 21/12) : le statut part dans
            # ManyReach, dans le compte de la fiche, puis la fiche se ferme. En
            # cas d'échec elle reste ouverte et l'erreur est écrite au journal.
            from datetime import datetime as _dt, timezone as _tz
            alert_id = (form.get("alert_id") or "").strip()
            _semail = (form.get("email") or "").strip().lower()
            _scid = (form.get("client_id") or "").strip()
            _post_client = _scid or None
            try:
                from src import statut_manuel as _sm
                from src.manyreach import (ManyReachClient as _MRC9,
                                           workspace_api_keys as _wak9)
                _k9 = _wak9().get(_scid) if _scid else None
                with (_MRC9(api_key=_k9, timeout=20.0) if _k9 else _MRC9(timeout=20.0)) as _mr9:
                    log_status = _sm.poser(_mr9, form.get("statut") or "", _semail,
                                           form.get("prospect_id") or "")
                if alert_id:
                    kvstore.dismiss_alert(alert_id)
                _sintent = "manual_reply"
            except Exception as e:  # noqa: BLE001
                log_status = f"❌ Statut non posé dans ManyReach : {str(e)[:200]}"
                _sintent = "error"
                _ajax_echec = True
            if kvstore.kv_available():
                kvstore.log_action({
                    "at": _dt.now(_tz.utc).isoformat(),
                    "from": _semail or (alert_id.split("|", 1)[1] if "|" in alert_id else ""),
                    "subject": "Statut posé depuis le tableau de bord",
                    "intent": _sintent,
                    "status": log_status,
                    "reply": "",
                    "response": "",
                })
        elif action == "reply_manyreach":
            # Réponse manuelle de Rudy ENVOYÉE VIA L'API ManyReach (endpoint
            # /messages/reply). Marche même pour les replies orphelins que l'UI
            # ManyReach n'affiche pas. Envoi déclenché explicitement par Rudy.
            from datetime import datetime as _dt, timezone as _tz
            mid = (form.get("message_id") or "").strip()
            body_txt = (form.get("body") or "").strip()
            from_email = (form.get("from_email") or "").strip() or None
            alert_id = (form.get("alert_id") or "").strip()
            _pem = (form.get("prospect_email") or "").strip()
            _rcid = (form.get("client_id") or "").strip()
            log_status = ""
            _sur_envoi = False
            # ID RETROUVÉ À L'ENVOI (Rudy 11/11, cas philippemessager29). Certaines
            # alertes n'ont pas d'id de message : il ne restait alors que le
            # mailto, donc aucune façon de répondre depuis le dashboard. On va le
            # chercher dans le fil du prospect — dans SON compte, espace compris.
            if not mid and _pem:
                try:
                    from src.manyreach import (ManyReachClient as _MRC3,
                                               workspace_api_keys as _wak6)
                    _k6 = _wak6().get(_rcid) if _rcid else None
                    _c6 = (_MRC3(api_key=_k6, timeout=10.0) if _k6
                           else _MRC3(timeout=10.0))
                    with _c6 as _mr6:
                        _last6 = None
                        for _m6 in _mr6.list_replies(email_from=_pem):
                            if _last6 is None or _m6.created_at > _last6.created_at:
                                _last6 = _m6
                        if _last6 is not None:
                            mid = _last6.message_id
                            if not from_email:
                                from_email = _last6.to_email or None
                        else:
                            # E-MAIL REÇU HORS MANYREACH (Rudy 18/12) : aucune
                            # réponse enregistrée pour ce prospect. On répond
                            # alors sur NOTRE dernier envoi : même fil, même boîte.
                            _p6 = _mr6.find_prospect_by_email(_pem)
                            _env6 = [m for m in (_mr6.get_prospect_thread(_p6.prospect_id)
                                                 if _p6 else [])
                                     if str(m.type).startswith("Sent")]
                            if _env6:
                                _d6 = max(_env6, key=lambda m: m.created_at)
                                mid = _d6.message_id
                                _sur_envoi = True
                                if not from_email:
                                    from_email = _d6.from_email or None
                except Exception as _e6:  # noqa: BLE001
                    log_status = f"❌ Réponse ManyReach : fil introuvable ({str(_e6)[:120]})"
            if not mid or not body_txt:
                log_status = log_status or (
                    "❌ Réponse ManyReach : aucun message auquel répondre pour "
                    f"{_pem or 'ce prospect'} — réponds depuis ton client mail")
            else:
                # texte saisi → HTML (sauts de ligne → <br>), en échappant le HTML.
                body_html = html.escape(body_txt).replace("\n", "<br>")
                try:
                    from src.manyreach import (ManyReachClient,
                                               workspace_api_keys as _wak7)
                    # Clé de l'ESPACE si l'alerte en vient : avec la clé du compte
                    # principal, l'envoi échouerait (11/11).
                    _k7 = _wak7().get(_rcid) if _rcid else None
                    # 40s (budget Vercel = 60s) : un envoi ManyReach dépasse
                    # souvent 20s. À 12s ça timeoutait alors que l'email PARTAIT.
                    with (ManyReachClient(api_key=_k7, timeout=40.0) if _k7
                          else ManyReachClient(timeout=40.0)) as _mr:
                        _mr.send_reply(
                            message_id=mid,
                            body_html=body_html,
                            send_as_reply=True,
                            from_email=from_email,
                        )
                    log_status = f"✉️ Réponse envoyée via ManyReach{(' (compte ' + from_email + ')') if from_email else ''}"
                    # Une fois répondu → on masque l'alerte.
                    if alert_id:
                        try:
                            kvstore.dismiss_alert(alert_id)
                        except Exception:  # noqa: BLE001
                            pass
                except Exception as e:  # noqa: BLE001
                    _es = str(e).lower()
                    _transient = any(k in _es for k in (
                        "timed out", "timeout", "read operation",
                        "connection", "temporarily",
                    ))
                    if _transient:
                        # AMBIGU : ManyReach a probablement reçu l'envoi mais a
                        # répondu trop lentement. On NE marque PAS erreur rouge et
                        # on NE masque PAS l'alerte : Rudy vérifie le fil et ne
                        # renvoie que si besoin (évite un doublon).
                        log_status = ("⏳ Envoi lancé mais confirmation ManyReach lente "
                                      "(timeout) — l'email est probablement parti, vérifie "
                                      "le fil avant de renvoyer.")
                    elif _sur_envoi:
                        # ManyReach ne répond qu'à un message qu'il a reçu, et
                        # celui-ci est arrivé hors de lui : on le dit clairement.
                        log_status = ("❌ ManyReach n'a pas voulu envoyer : cet e-mail est arrivé "
                                      f"hors de lui. Réponds à {_pem} depuis ta messagerie "
                                      f"({str(e)[:120]})")
                    else:
                        log_status = f"❌ Réponse ManyReach échouée : {str(e)[:200]}"
            _ok = log_status.startswith("✉️")
            _soft = log_status.startswith("⏳")
            if kvstore.kv_available():
                # 'from' = l'email du prospect (extrait de l'alert_id "at|email")
                _pemail = alert_id.split("|", 1)[1] if "|" in alert_id else ""
                kvstore.log_action({
                    "at": _dt.now(_tz.utc).isoformat(),
                    "from": _pemail,
                    "subject": "✍ Réponse manuelle (dashboard)",
                    # succès → 'manual_reply' (apparaît en envoi). Timeout transitoire
                    # → 'manual_reply' aussi (PAS d'erreur rouge : l'envoi est
                    # probablement parti, l'alerte se masquera seule via le supersede
                    # si un Sent apparaît dans le fil). Vraie erreur → 'error'.
                    "intent": "error" if (not _ok and not _soft) else "manual_reply",
                    "status": log_status,
                    "reply": "",
                    "response": body_txt[:1000],
                })
        elif action == "ai_close":
            # RÉPONSE AUTO (IA) : Rudy ne veut pas traiter ce lead à la main → l'IA
            # génère une CLÔTURE POLIE (remercie + décline en douceur, aucun
            # engagement) et l'envoie dans le fil ManyReach. L'alerte est masquée.
            from datetime import datetime as _dt, timezone as _tz
            alert_id = (form.get("alert_id") or "").strip()
            pid = (form.get("prospect_id") or "").strip()
            email = (form.get("email") or "").strip().lower()
            log_status = ""
            resp_preview = ""
            try:
                from src.manyreach import ManyReachClient
                # timeout 40s (budget Vercel = 60s) : l'envoi ManyReach délivre
                # vraiment l'email côté serveur et peut être lent (>20s observé).
                with ManyReachClient(timeout=40.0) as _mr:
                    # draft_polite_close n'utilise PAS les données prospect → on ne
                    # charge QUE le thread (par prospect_id si dispo, sinon via email).
                    # Plus d'appel get_prospect inutile.
                    thread = None
                    if pid:
                        try:
                            thread = _mr.get_prospect_thread(int(pid))
                        except Exception:  # noqa: BLE001
                            thread = None
                    if thread is None and email:
                        _p = _mr.find_prospect_by_email(email)
                        thread = _mr.get_prospect_thread(_p.prospect_id) if _p else []
                    thread = sorted(thread or [], key=lambda mm: mm.created_at)
                    replies = [mm for mm in thread if mm.type == "Reply"]
                    sents = [mm for mm in thread if mm.type in ("Sent", "SentManual")]
                    last_reply = replies[-1] if replies else None
                    # ANTI-DOUBLON : si une réponse (Sent) existe DÉJÀ après le dernier
                    # reply, le fil a déjà été répondu (par le bot, Rudy, ou un envoi
                    # précédent dont le timeout avait masqué le succès) → on ne renvoie
                    # PAS, on retire juste l'alerte. Gère l'ambiguïté d'un timeout d'envoi.
                    already_answered = bool(last_reply and any(
                        mm.created_at > last_reply.created_at for mm in sents
                    ))
                    if not replies:
                        log_status = "❌ Réponse auto : aucun reply trouvé pour ce prospect"
                    elif already_answered:
                        log_status = "✅ Déjà répondu dans le fil ManyReach — alerte retirée (pas de doublon)"
                        if alert_id:
                            try:
                                kvstore.dismiss_alert(alert_id)
                            except Exception:  # noqa: BLE001
                                pass
                    else:
                        original_outreach = sents[0] if sents else None
                        sender = original_outreach.from_email if original_outreach else None
                        # Style guide (voix de Rudy) pour le drafter.
                        try:
                            style_guide = (ROOT / "training_examples.md").read_text(encoding="utf-8")
                        except Exception:  # noqa: BLE001
                            style_guide = ""
                        from src.drafter import Drafter
                        _draft = Drafter().draft_polite_close(
                            reply=last_reply,
                            prospect=None,
                            original_outreach=original_outreach,
                            style_guide=style_guide,
                        )
                        if not _draft.body_html:
                            log_status = "❌ Réponse auto : l'IA n'a pas produit de texte"
                        else:
                            _mr.send_reply(
                                message_id=last_reply.message_id,
                                body_html=_draft.body_html,
                                send_as_reply=True,
                                from_email=sender,
                            )
                            resp_preview = _draft.body_html
                            log_status = f"🤖 Clôture IA envoyée via ManyReach{(' (compte ' + sender + ')') if sender else ''}"
                            if alert_id:
                                try:
                                    kvstore.dismiss_alert(alert_id)
                                except Exception:  # noqa: BLE001
                                    pass
            except Exception as e:  # noqa: BLE001
                log_status = f"❌ Réponse auto échouée : {str(e)[:200]}"
            # Succès = envoi IA (🤖) OU déjà répondu (✅) → pas une erreur.
            _ok = log_status.startswith("🤖") or log_status.startswith("✅")
            if kvstore.kv_available():
                _pemail = email or (alert_id.split("|", 1)[1] if "|" in alert_id else "")
                kvstore.log_action({
                    "at": _dt.now(_tz.utc).isoformat(),
                    "from": _pemail,
                    "subject": "🤖 Réponse auto IA (clôture)",
                    "intent": "manual_reply" if _ok else "error",
                    "status": log_status,
                    "reply": "",
                    "response": resp_preview[:1000],
                })
        elif action == "run_spaces":
            # Passage sur les ESPACES secondaires (workspaces ManyReach). Meme
            # logique que /api/cron_spaces : cf. src/spaces.py.
            from datetime import datetime as _dt, timezone as _tz
            try:
                from src.spaces import run_spaces as _run_spaces
                _res = _run_spaces()
                if _res.get("note"):
                    log_status = f"🖱 Espaces : {_res['note']}"
                else:
                    _det = ", ".join(f"{k}={v}" for k, v in (_res.get("spaces") or {}).items())
                    log_status = f"🖱 Espaces traités ({_det or 'aucun'})"
            except Exception as e:  # noqa: BLE001
                log_status = f"❌ Espaces : {str(e)[:200]}"
            if kvstore.kv_available():
                kvstore.log_action({
                    "at": _dt.now(_tz.utc).isoformat(),
                    "from": "",
                    "subject": "🖱 Lancer les espaces",
                    "intent": "manual_reply" if log_status.startswith("🖱") else "error",
                    "status": log_status,
                    "reply": "",
                    "response": "",
                })
        elif action == "run_now" or action == "run_email":
            # Lancement manuel synchrone du bot. Si action=run_email + champ
            # only_email présent, on force le traitement de CE prospect précis
            # (ignore cache, idempotence thread, send_lock).
            only_email = (form.get("only_email") or "").strip().lower()
            os.environ.setdefault("LOG_DIR", "/tmp/mr-logs")
            from datetime import datetime as _dt, timezone as _tz
            log_status = "exécuté"
            try:
                scripts_dir = str(ROOT / "scripts")
                if scripts_dir not in sys.path:
                    sys.path.insert(0, scripts_dir)
                import run_bot
                old_argv = sys.argv
                os.environ["RUN_BUDGET_SECONDS"] = "35"
                if action == "run_email" and only_email:
                    # Mode ciblé : un seul prospect. PAS de --reprocess → on garde
                    # l'idempotence thread (si un Sent existe déjà après le reply,
                    # on skip → plus de double-envoi quand on force 2x le même).
                    # Mais si l'envoi précédent avait échoué (pas de Sent), on retry.
                    sys.argv = [
                        "run_bot",
                        "--no-dry-run",
                        "--only-email", only_email,
                        "--ignore-window",
                    ]
                    log_status = f"exécuté pour {only_email}"
                else:
                    sys.argv = [
                        "run_bot",
                        "--no-dry-run",
                        "--limit", "5",
                        "--ignore-window",
                        "--since-days", "3",
                    ]
                try:
                    run_bot.main()
                    # ESPACES (16/09) : la clé du compte principal ne voit pas les
                    # workspaces → un prospect Cmaclim n'était jamais retrouvé par
                    # « Forcer ». On repasse donc aussi dans chaque espace.
                    if action == "run_email" and only_email:
                        from src.spaces import list_spaces
                        for _sp in list_spaces():
                            os.environ["RUN_BUDGET_SECONDS"] = "20"
                            sys.argv = sys.argv[:1] + [
                                "--no-dry-run", "--only-email", only_email,
                                "--ignore-window", "--space", _sp,
                            ]
                            try:
                                run_bot.main()
                            except SystemExit:
                                pass
                finally:
                    sys.argv = old_argv
            except SystemExit:
                pass
            except Exception as e:  # noqa: BLE001
                import traceback
                log_status = f"erreur ({e})"
                traceback.print_exc()
            # Trace dans le dashboard pour que Rudy voie que le bouton a bien tourné
            if kvstore.kv_available():
                kvstore.log_action({
                    "at": _dt.now(_tz.utc).isoformat(),
                    "from": "(manuel)",
                    "subject": "🖱 Lancer maintenant",
                    "intent": "run_now",
                    "status": log_status,
                    "reply": "",
                    "response": "",
                })
        elif action == "diagnose_prospect":
            # Visibilité sur l'état exact d'un prospect : statut MR, thread,
            # idempotence, KV processed → permet à Rudy de comprendre lui-même
            # pourquoi le bot ignore un email (au lieu de me demander à chaque
            # fois).
            from datetime import datetime as _dt, timezone as _tz
            diag_email = (form.get("only_email") or "").strip().lower()
            diag_result = ""
            # TOUS LES COMPTES (Rudy 19/10). Le diagnostic n'interrogeait QUE le
            # compte principal : cherchant trois prospects de l'espace Laeris, il
            # a trouvé leurs homonymes de Webmarketing Conseil (mêmes adresses,
            # fiches différentes) et répondu sur celles-là — « Reply : aucun »,
            # exact pour le mauvais compte. On balaie donc le principal ET chaque
            # espace, et on dit à chaque ligne de quel compte elle parle.
            _diag_lines: list[str] = []
            if diag_email:
                from src.manyreach import ManyReachClient, workspace_api_keys as _wak5
                _wk5 = _wak5()
                _names5 = {c.get("id"): c.get("name")
                           for c in (kvstore.get_clients() or [])}
                for _acc in [None] + sorted(_wk5):
                    _lbl5 = (_names5.get(_acc) or _acc) if _acc else "Compte principal"
                    try:
                        _k5 = _wk5.get(_acc) if _acc else None
                        _c5 = (ManyReachClient(api_key=_k5, timeout=8.0) if _k5
                               else ManyReachClient(timeout=8.0))
                        with _c5 as mr:
                            prospect = mr.find_prospect_by_email(diag_email)
                            if not prospect:
                                continue
                            thread = mr.get_prospect_thread(prospect.prospect_id)
                            replies = sorted([m for m in thread if m.type == "Reply"], key=lambda m: m.created_at)
                            sents = sorted([m for m in thread if m.type in ("Sent", "SentManual")], key=lambda m: m.created_at)
                            last_reply = replies[-1] if replies else None
                            last_sent = sents[-1] if sents else None
                            sent_after_reply = bool(last_reply and last_sent and last_sent.created_at > last_reply.created_at)
                            kv_processed = False
                            if last_reply and kvstore.kv_available():
                                # Dans un ESPACE la clé d'idempotence est
                                # préfixée (cf. _pid de run_bot) : sans le
                                # préfixe, le diagnostic répondait toujours
                                # « KVprocessed=non » pour un espace.
                                _mid5 = last_reply.message_id
                                kv_processed = kvstore.is_kv_processed(
                                    f"{_acc}:{_mid5}" if _acc else _mid5)
                            # Le bot ne SAUTE que sur un statut TERMINAL (cf.
                            # run_bot : Unsub / Hostile). Il ne filtre PAS sur
                            # Interested/MeetingBooked/etc. — la liste "statuts
                            # importants" ne sert qu'au mode --important-only,
                            # que le cron n'utilise pas. L'ancienne liste codee
                            # en dur ici affichait "hors liste traitee par le
                            # bot" pour un MeetingBooked parfaitement traite :
                            # un faux diagnostic qui envoie chercher le probleme
                            # au mauvais endroit.
                            terminal_statuses = ("Unsub", "Hostile")
                            reasons = []
                            if prospect.sending_status in terminal_statuses:
                                reasons.append(f"⛔ statut terminal ({prospect.sending_status}) — skip silencieux")
                            if sent_after_reply:
                                reasons.append(f"⛔ Sent après Reply (idempotence — bot considère déjà répondu)")
                            if kv_processed:
                                reasons.append(f"⛔ KV processed (déjà traité dans un run précédent)")
                            if not reasons:
                                reasons.append("✅ Devrait être traité au prochain cron (5 min)")
                            _diag_lines.append(
                                f"[{_lbl5}] {diag_email} (id={prospect.prospect_id}) | "
                                f"statut={prospect.sending_status} sendingActive={prospect.sending_active} | "
                                f"Reply: {last_reply.created_at.isoformat() if last_reply else 'aucun'} | "
                                f"Sent: {last_sent.created_at.isoformat() if last_sent else 'aucun'} | "
                                f"SentAfterReply={'OUI' if sent_after_reply else 'non'} | "
                                f"KVprocessed={'OUI' if kv_processed else 'non'} | "
                                f"→ {' / '.join(reasons)}"
                            )
                    except Exception as e:  # noqa: BLE001
                        _diag_lines.append(f"[{_lbl5}] ❌ {str(e)[:150]}")
                if _diag_lines:
                    diag_result = "\n".join(_diag_lines)
                else:
                    _ws5 = ", ".join(sorted(_wk5)) or "aucun espace configuré"
                    diag_result = (f"❌ {diag_email} introuvable — ni dans le compte "
                                   f"principal, ni dans les espaces ({_ws5})")
            else:
                diag_result = "❌ email vide"
            if kvstore.kv_available():
                kvstore.log_action({
                    "at": _dt.now(_tz.utc).isoformat(),
                    "from": "(diagnostic)",
                    "subject": f"📋 Diag {diag_email}",
                    "intent": "diagnose",
                    # Plusieurs comptes = plusieurs lignes : on les garde toutes
                    # dans le statut (sur une ligne), sinon le diagnostic d'un
                    # espace etait coupe par la troncature.
                    "status": diag_result.replace("\n", "   •   ")[:900],
                    "reply": "",
                    "response": diag_result,
                })
        elif action == "save_client":
            # Créer / mettre à jour un compte client (multi-clients).
            from src.clients import slugify
            name = (form.get("name") or "").strip()
            cid = (form.get("client_id") or "").strip()
            if name:
                clients = kvstore.get_clients()

                def _split(s: str) -> list[str]:
                    return [x.strip() for x in re.split(r"[,\n;]+", s or "") if x.strip()]

                payload = {
                    "name": name,
                    "contact_email": (form.get("contact_email") or "").strip(),
                    "description": (form.get("description") or "").strip(),
                    "mailboxes": _split(form.get("mailboxes", "")),
                    "campaigns": _split(form.get("campaigns", "")),
                    "tone": (form.get("tone") or "").strip(),
                    "link": (form.get("link") or "").strip(),
                    "guidelines": (form.get("guidelines") or "").strip(),
                    "examples": (form.get("examples") or "").strip(),
                    "offer_context": (form.get("offer_context") or "").strip(),
                    "signature": (form.get("signature") or "").strip(),
                    "is_default": form.get("is_default") == "1",
                }
                if not cid:
                    cid = slugify(name)
                    existing = {c.get("id") for c in clients}
                    base, i = cid, 2
                    while cid in existing:
                        cid, i = f"{base}-{i}", i + 1
                payload["id"] = cid
                # Un seul client par défaut : si celui-ci l'est, on retire le flag ailleurs.
                if payload["is_default"]:
                    for c in clients:
                        c["is_default"] = False
                # Upsert par id.
                idx = next((k for k, c in enumerate(clients) if c.get("id") == cid), None)
                if idx is None:
                    clients.append(payload)
                else:
                    clients[idx] = payload
                kvstore.set_clients(clients)
        elif action == "delete_client":
            cid = (form.get("client_id") or "").strip()
            if cid:
                kvstore.set_clients([c for c in kvstore.get_clients() if c.get("id") != cid])
        elif action == "set_client_email":
            # Saisie de l'email client depuis le bloc "Email de transfert" : on ne
            # touche QUE contact_email (save_client réécrirait toute la fiche).
            cid = (form.get("client_id") or "").strip()
            new_email = (form.get("contact_email") or "").strip()
            if cid and new_email:
                clients = kvstore.get_clients()
                for c in clients:
                    if c.get("id") == cid:
                        c["contact_email"] = new_email
                kvstore.set_clients(clients)
        elif action == "assign_client":
            # Triage manuel d'une alerte "à trier" → on mémorise l'assignation ET
            # on APPREND (mailbox/campagne) pour que le bot trie seul ensuite.
            from src import clients as _cl
            cid = (form.get("client_id") or "").strip()
            alert_id = (form.get("alert_id") or "").strip()
            sender_mb = (form.get("sender_mailbox") or "").strip()
            camp = (form.get("campaign_id") or "").strip()
            if cid and alert_id:
                kvstore.set_triage(alert_id, cid)
                clients = kvstore.get_clients()
                match = next((c for c in clients if c.get("id") == cid), None)
                if match and (sender_mb or camp):
                    upd = _cl.learn(match, sender_mb, camp)
                    kvstore.set_clients([upd if c.get("id") == cid else c for c in clients])
        elif action == "mark_handoff":
            # Clic sur "Mettre en relation" → +1 prospect transmis (1x/conversation).
            from datetime import datetime as _dt, timezone as _tz
            cid = (form.get("client_id") or "").strip()
            email = (form.get("prospect_email") or "").strip().lower()
            if cid and email and kvstore.record_handoff(f"{cid}|{email}"):
                # 1re fois seulement : on ARCHIVE la fiche complète du transfert
                # (société, contact, campagne, message, conversation) pour le
                # rapport mois par mois du compte (Rudy 01/10).
                try:
                    kvstore.add_handoff_record(
                        _handoff_record(form.get("alert_id") or "", cid, email)
                    )
                except Exception:  # noqa: BLE001
                    pass
                kvstore.log_action({
                    "at": _dt.now(_tz.utc).isoformat(),
                    "from": email,
                    "subject": "🤝 Prospect transmis au client",
                    "intent": "handoff",
                    "status": "Prospect transmis au client (mise en relation)",
                    "reply": "",
                    "response": "",
                    "client_id": cid,
                })
        elif action == "lecon":
            # APPRENTISSAGE PROGRESSIF (Rudy 14/11 : « j'aimerais que tu
            # apprennes de toi-même progressivement, c'est fatigant »).
            # Un clic = un exemple étiqueté, relu par le classifieur au passage
            # suivant. Ça remplace mes rattrapages de formulation au cas par cas,
            # qui laissaient toujours passer la tournure d'après.
            from datetime import datetime as _dt, timezone as _tz
            _verdict = (form.get("verdict") or "").strip()
            _extrait = (form.get("extrait") or "").strip()
            _lmail = (form.get("from_email") or "").strip()
            _lalert = (form.get("alert_id") or "").strip()
            _intent = ("not_interested_polite" if _verdict == "refus"
                       else "ask_more_info")
            if _extrait:
                try:
                    kvstore.add_lecon(_extrait, _intent, _lmail)
                    _lst = ("refus (réponse type, plus d'alerte)"
                            if _verdict == "refus" else "à remonter en alerte")
                    log_status = f"🎓 Leçon retenue : {_lmail or '(?)'} → {_lst}"
                except Exception as _e:  # noqa: BLE001
                    log_status = f"❌ Leçon non retenue : {str(_e)[:150]}"
                # « Pas une alerte » ferme aussi la ligne : c'est le geste normal.
                if _verdict == "refus" and _lalert:
                    try:
                        kvstore.dismiss_alert(_lalert)
                    except Exception:  # noqa: BLE001
                        pass
            else:
                log_status = "❌ Leçon vide (pas de texte à retenir)"
            if kvstore.kv_available():
                kvstore.log_action({
                    "at": _dt.now(_tz.utc).isoformat(),
                    "from": _lmail, "subject": "🎓 Correction du tri",
                    "intent": "manual_reply", "status": log_status,
                    "reply": "", "response": "",
                })
        elif action == "drop_attente":
            # « J'ai repondu » : on retire la ligne. Le moteur de relance la
            # remettrait si le prospect reste le dernier a avoir parle, ce qui
            # est exactement le filet voulu.
            from datetime import datetime as _dt, timezone as _tz  # noqa: PLC0415
            _aem = (form.get("email") or "").strip().lower()
            if _aem:
                try:
                    kvstore.drop_attente(_aem)
                    log_status = f"⏳ Retire de la liste d'attente : {_aem}"
                except Exception as _e:  # noqa: BLE001
                    log_status = f"❌ Non retire : {str(_e)[:150]}"
                if kvstore.kv_available():
                    kvstore.log_action({
                        "at": _dt.now(_tz.utc).isoformat(),
                        "from": _aem, "subject": "⏳ Attente soldee",
                        "intent": "manual_reply", "status": log_status,
                        "reply": "", "response": "",
                    })
        elif action == "drop_lecon":
            # Clic par erreur sur un bouton d'apprentissage : on efface la lecon
            # ET on rouvre l'alerte, sinon l'un des deux degats reste.
            from datetime import datetime as _dt, timezone as _tz  # noqa: PLC0415
            _lem2 = (form.get("email") or "").strip().lower()
            if _lem2:
                try:
                    _nl = kvstore.drop_lecons_de(_lem2)
                    _na = kvstore.restore_alerts_de(_lem2)
                    log_status = (f"↩ Leçon annulée pour {_lem2} : {_nl} leçon(s) "
                                  f"effacée(s), {_na} alerte(s) rouverte(s)")
                except Exception as _e:  # noqa: BLE001
                    log_status = f"❌ Leçon non annulée : {str(_e)[:150]}"
                if kvstore.kv_available():
                    kvstore.log_action({
                        "at": _dt.now(_tz.utc).isoformat(),
                        "from": _lem2, "subject": "↩ Leçon annulée",
                        "intent": "manual_reply", "status": log_status,
                        "reply": "", "response": "",
                    })
        elif action == "demande_maquette":
            # Bouton « Envoyer maquette » (Rudy 30/11) : la demande part dans la
            # file du PC, et la discussion se ferme ici comme il l'a demandé.
            from src import maquettes as _maq
            _mem = (form.get("email") or "").strip().lower()
            _maid = (form.get("alert_id") or "").strip()
            if _mem:
                _maq.demander(_mem, {
                    "prospect_id": (form.get("prospect_id") or "").strip(),
                    "message_id": (form.get("message_id") or "").strip(),
                    "reply_at": (form.get("reply_at") or "").strip(),
                    "alert_id": _maid,
                })
            if _maid:
                kvstore.dismiss_alert(_maid)
        elif action == "annuler_maquette":
            from src import maquettes as _maq
            _mem = (form.get("email") or "").strip().lower()
            if _mem:
                _maq.annuler(_mem)
        elif action == "plan_relance":
            # Ajout a la main : une date donnee au telephone, ou un prospect
            # traite avant que le bot sache lire ces dates.
            from datetime import datetime as _dt, timezone as _tz  # noqa: PLC0415
            _rem = (form.get("email") or "").strip().lower()
            _rle = (form.get("le") or "").strip()[:10]
            _rdit = (form.get("dit") or "").strip()
            if _rem and len(_rle) == 10:
                try:
                    kvstore.plan_relance(_rem, _rle, _rdit, {"source": "manuel"})
                    log_status = f"📅 Relance programmée le {_rle} pour {_rem}"
                except Exception as _e:  # noqa: BLE001
                    log_status = f"❌ Relance non programmée : {str(_e)[:150]}"
            else:
                log_status = "❌ Relance non programmée (email ou date manquant)"
            if kvstore.kv_available():
                kvstore.log_action({
                    "at": _dt.now(_tz.utc).isoformat(),
                    "from": _rem, "subject": "📅 Relance programmée",
                    "intent": "manual_reply", "status": log_status,
                    "reply": _rdit[:500], "response": "",
                })
        elif action == "drop_relance":
            # Annuler un rendez-vous de relance (Rudy 16/11). Le prospect a
            # peut-etre signe ailleurs, ou la date n'a plus de sens : une
            # relance programmee doit pouvoir etre retiree d'un clic.
            from datetime import datetime as _dt, timezone as _tz  # noqa: PLC0415
            _rem = (form.get("email") or "").strip().lower()
            if _rem:
                try:
                    kvstore.drop_relance(_rem)
                    log_status = f"📅 Relance annulée pour {_rem}"
                except Exception as _e:  # noqa: BLE001
                    log_status = f"❌ Relance non annulée : {str(_e)[:150]}"
                if kvstore.kv_available():
                    kvstore.log_action({
                        "at": _dt.now(_tz.utc).isoformat(),
                        "from": _rem, "subject": "📅 Relance annulée",
                        "intent": "manual_reply", "status": log_status,
                        "reply": "", "response": "",
                    })
        elif action == "recover_alerts":
            # RATTRAPAGE DES ALERTES PERDUES (Rudy 19/10, espace Laeris).
            # Le bot avait bien classé trois réponses en pistes — les tags bot:*
            # sont sur les fiches ManyReach — mais AUCUNE alerte n'est arrivée au
            # dashboard (Laeris affichait 0). Le tag, lui, survit à une écriture
            # KV ratée : c'est la seule trace exploitable après coup. On relit
            # donc les prospects porteurs d'un tag de piste et on reconstruit
            # l'alerte manquante depuis leur dernière réponse.
            # Idempotent : un prospect qui a déjà une alerte (ou dont l'alerte a
            # été fermée d'un ✕) est sauté — relancer ne crée jamais de doublon.
            from datetime import datetime as _dt, timezone as _tz
            from src.actions import ALERT_ONLY as _AO, INTENT_PROSPECT_UPDATE as _IPU
            from src.classifier import _strip_html as _sh, _trim_quoted_history as _tq
            from src.manyreach import ManyReachClient as _MRC2, workspace_api_keys as _wak4
            _tag2intent = {
                _t: _i for _i in _AO
                for _t in (_IPU.get(_i) or (None, None, []))[2]
            }
            # ESPACES : toutes les touches, pas seulement les pistes (Rudy 19/10).
            # Un espace n'envoie plus rien ; un refus poli y était donc traité en
            # silence et devenait invisible (aubergecusance, plachaise,
            # commande.vetc.lancry, classés bot:not-interested avant le
            # correctif). On rattrape donc TOUS les tags du bot sauf ceux qui
            # doivent rester muets.
            _MUETS = ("unsubscribe", "hostile", "bounce_or_auto")
            _tag2intent_espace = {
                _t: _i for _i, _v in _IPU.items() if _i not in _MUETS
                for _t in (_v[2] or [])
            }
            _wk4 = _wak4()
            _cid_t = (form.get("client_id") or "").strip()
            # Pas de bascule d'onglet : Rudy veut rester où il est (19/10).
            _diag: list[str] = []
            _restore = (form.get("mode") or "").strip() == "restore"
            _restored = 0
            # Déjà alertés = on ne recrée rien pour eux (on regarde les ALERTES,
            # pas tout le journal : un prospect peut avoir une ligne "silencieux"
            # et pourtant aucune alerte — c'est exactement le cas à rattraper).
            # email -> entrée d'alerte trouvée (et non plus un simple set) : quand
            # on saute une fiche, on peut dire POURQUOI son alerte n'apparaît pas
            # (Rudy 19/10 : « 4 avaient déjà une alerte » et l'espace en affiche 0).
            _have: dict = {}
            for _src in (kvstore.recent_alerts(),
                         kvstore.recent_actions(kvstore.MAX_LOG_ENTRIES)):
                for _a in (_src or []):
                    if (_a.get("intent") in ALERT_INTENTS
                            or "ALERTE" in str(_a.get("status", ""))):
                        for _k in ("prospect_email", "from"):
                            _v = str(_a.get(_k) or "").lower().strip()
                            if _v and _v not in _have:
                                _have[_v] = _a

            def _foreign_tokens(_a: dict) -> bool:
                _blob = (f"{_a.get('status', '')} {_a.get('subject', '')} "
                         f"{_a.get('response', '')} {_a.get('intent', '')}").lower()
                return any(t in _blob for t in (
                    "linkedin", "cookies manquants", "prospect_perso",
                    "prospect-perso"))
            _dism = kvstore.get_dismissed_alerts() or set()
            _names = {c.get("id"): c.get("name") for c in (kvstore.get_clients() or [])}
            # Compte visé, sinon tous : le compte principal puis chaque espace.
            if _cid_t:
                _targets = [_cid_t]
            else:
                _targets = [None] + sorted(_wk4)
            _MAXREC = int(os.environ.get("RECOVER_ALERTS_MAX", "30"))
            _done_n, _errs = 0, []
            for _tc in _targets:
                if _done_n >= _MAXREC:
                    break
                _lbl = _names.get(_tc) or _tc or "Compte principal"
                _scan = _skip = _norep = 0
                try:
                    # Un ESPACE a sa propre clé API : sans elle on lirait les
                    # données du compte principal et on les étiquetterait au nom
                    # de l'espace. On le dit au lieu de produire du faux.
                    if _tc and _tc not in _wk4 and not any(
                            c.get("id") == _tc and c.get("is_default")
                            for c in (kvstore.get_clients() or [])):
                        _diag.append(f"<b>{html.escape(_lbl)}</b> : aucune clé API "
                                     f"d'espace (variable MANYREACH_API_KEY_"
                                     f"{html.escape(str(_tc).upper())} absente) — "
                                     f"rien à relire.")
                        continue
                    _key = _wk4.get(_tc) if _tc else None
                    _m2 = (_MRC2(api_key=_key, timeout=8.0) if _key
                           else _MRC2(timeout=8.0))
                    with _m2 as _mr2:
                        # Sur un espace on ratisse toutes les touches ; sur le
                        # compte principal, seulement les pistes (sinon on
                        # remonterait des centaines de refus déjà répondus).
                        _map2 = _tag2intent_espace if _tc else _tag2intent
                        _lead_tags = [t for t in _mr2.list_tags()
                                      if t.title in _map2]
                        if not _lead_tags:
                            _diag.append(f"<b>{html.escape(_lbl)}</b> : aucun tag de "
                                         f"piste sur ce compte — le bot n'y a encore "
                                         f"classé aucune réponse en lead.")
                            continue
                        # DU PLUS RÉCENT AU PLUS ANCIEN (Rudy 30/10, cas Le Prieuré
                        # de Beaupré). On ne lisait qu'UNE page de 30 fiches par
                        # tag, servies de la plus ancienne à la plus récente : le
                        # prospect le plus récent de l'espace — justement celui
                        # qu'on cherche — tombait hors de portée. On ramasse donc
                        # plusieurs pages, puis on traite les ids décroissants.
                        _cands: list = []
                        _vus: set = set()
                        for _tg in _lead_tags:
                            for _p0 in _mr2.prospects_by_tag(_tg.tag_id, max_pages=4):
                                if _p0.prospect_id in _vus:
                                    continue
                                _vus.add(_p0.prospect_id)
                                _cands.append((_tg, _p0))
                        _cands.sort(key=lambda t: t[1].prospect_id, reverse=True)
                        for _tg, _p in _cands:
                            if _done_n >= _MAXREC:
                                break
                            _scan += 1
                            _em = (_p.email or "").lower().strip()
                            if not _em:
                                continue
                            if _em in _have:
                                _skip += 1
                                # MODE RESTAURATION (Rudy 19/10) : les quatre
                                # alertes Laeris étaient en base, correctement
                                # rattachées, mais MASQUÉES — alors qu'il ne
                                # les avait jamais vues. Ce mode rouvre celles
                                # dont le prospect porte encore un tag de
                                # piste. Explicite, jamais automatique : Rudy
                                # ferme aussi des alertes légitimement, et on
                                # ne va pas lui ressortir tout son historique.
                                if _restore:
                                    _exr = _have[_em]
                                    _exidr = (f"{_exr.get('at', '')}|"
                                              f"{(_exr.get('from') or '').lower()}")
                                    if _exidr in _dism:
                                        try:
                                            kvstore.restore_alert(_exidr)
                                            _restored += 1
                                            if len(_diag) < 24:
                                                _diag.append(
                                                    "&nbsp;&nbsp;↩ rouverte : "
                                                    + html.escape(_em))
                                        except Exception:  # noqa: BLE001
                                            pass
                                    continue
                                # POURQUOI elle ne s'affiche pas : on sort la
                                # fiche de l'alerte trouvée, telle quelle.
                                _ex = _have[_em]
                                _exid = (f"{_ex.get('at', '')}|"
                                         f"{(_ex.get('from') or '').lower()}")
                                _pq = []
                                if _exid in _dism:
                                    _pq.append("masquée par ✕")
                                if _foreign_tokens(_ex):
                                    _pq.append("écartée par le filtre "
                                               "linkedin/prospect_perso")
                                _pq.append(
                                    f"client_id={_ex.get('client_id')!r} · "
                                    f"intent={_ex.get('intent')!r} · "
                                    f"statut={str(_ex.get('status', ''))[:40]!r} · "
                                    f"du {str(_ex.get('at', ''))[:16]}")
                                if len(_diag) < 24:
                                    _diag.append(
                                        f"&nbsp;&nbsp;↳ {html.escape(_em)} : "
                                        + html.escape(" — ".join(_pq)))
                                continue
                            _thr = _mr2.get_prospect_thread(_p.prospect_id)
                            _reps = sorted(
                                [x for x in _thr if x.type == "Reply"],
                                key=lambda x: x.created_at)
                            if not _reps:
                                _norep += 1
                                continue
                            _last = _reps[-1]
                            _aid = f"{_last.created_at.isoformat()}|{_em}"
                            if _aid in _dism:
                                continue
                            _raw = _p.raw or {}
                            kvstore.log_action({
                                "at": _last.created_at.isoformat(),
                                "from": _p.email,
                                "subject": _last.subject,
                                "intent": _map2.get(_tg.title, "ask_more_info"),
                                "status": "🔔 ALERTE — rattrapée depuis ManyReach",
                                "reply": _tq(_sh(_last.body or ""))[:2000],
                                "response": "(alerte reconstruite : le bot avait "
                                            "classé cette réponse en piste)",
                                "prospect_id": _p.prospect_id,
                                "campaign_id": _last.campaign_id,
                                "prospect_email": _p.email,
                                "message_id": _last.message_id,
                                "client_id": _tc,
                                "client_name": _names.get(_tc),
                                "prospect_phone": _raw.get("phone"),
                                "company": _p.company or "",
                                "industry": _p.industry or "",
                                "job": _p.job_position or "",
                                "city": str(_raw.get("city") or ""),
                            })
                            kvstore.mark_alerted(_p.email)
                            _have[_em] = {}
                            _done_n += 1
                    _diag.append(
                        f"<b>{html.escape(_lbl)}</b> : {_scan} fiche(s) avec un tag "
                        f"de piste examinée(s) — {_skip} avaient déjà une alerte, "
                        f"{_norep} sans réponse exploitable.")
                except Exception as _e:  # noqa: BLE001
                    _errs.append(f"{_lbl} : {str(_e)[:160]}")
                    _diag.append(f"<b>{html.escape(_lbl)}</b> : ❌ "
                                 f"{html.escape(str(_e)[:160])}")
            _st = (f"🔎 Rattrapage : {_done_n} alerte(s) reconstruite(s)"
                   + (f" — erreurs {'; '.join(_errs)}" if _errs else ""))
            # Compte rendu AFFICHÉ (19/10) : la première version ne logait qu'une
            # ligne invisible dans le journal — Rudy a cliqué, rien ne bougeait et
            # rien n'expliquait pourquoi. Le détail par compte sort maintenant
            # dans la carte de rapport du dashboard.
            _diag_html = (
                '<div style="font-family:Arial,Helvetica,sans-serif;max-width:680px">'
                f'<p style="font-size:15px"><b>{_done_n} alerte(s) reconstruite(s)</b>'
                + (f' · <b>{_restored} rouverte(s)</b>' if _restore else "")
                + '</p><ul style="font-size:14px;line-height:1.7">'
                + "".join(f"<li>{d}</li>" for d in _diag)
                + '</ul><p style="font-size:13px;color:#6b6457">Une fiche « avait '
                'déjà une alerte » n\'est jamais recréée : si elle n\'apparaît pas '
                'dans la liste, c\'est que l\'alerte existe mais ne s\'affiche pas — '
                'dis-le-moi, c\'est un autre problème.</p></div>'
            )
            if kvstore.kv_available():
                kvstore.log_action({
                    "at": _dt.now(_tz.utc).isoformat(),
                    "from": "", "subject": "🔎 Rattrapage des alertes manquantes",
                    "intent": "recover_report",
                    "status": _st, "reply": "", "response": _diag_html,
                    "client_id": _cid_t or None,
                })
        elif action == "handoff_report":
            # Compte rendu des MISES EN RELATION d'un compte (Rudy 01/10) :
            # synthèse des leads puis le détail mois par mois, copiable en HTML
            # dans un email ou imprimable en PDF depuis le dashboard.
            from datetime import datetime as _dt, timezone as _tz
            cid = (form.get("client_id") or "").strip()
            clients = kvstore.get_clients()
            client = next((c for c in clients if c.get("id") == cid), None)
            if client is None and clients:
                client = clients[0]
            if client is not None:
                _post_client = client.get("id")
                _cid_r = str(client.get("id") or "")
                recs = [r for r in kvstore.handoff_records()
                        if str(r.get("client_id") or "") == _cid_r]
                # RATTRAPAGE : les transferts cliqués AVANT l'archivage (01/10) ne
                # laissaient qu'une trace « déjà transmis ». On reconstruit leur
                # fiche depuis l'alerte du prospect (date = date de sa réponse) et
                # on l'archive, pour que le rapport couvre bien TOUS les mois.
                try:
                    _known = {str(r.get("email") or "").lower() for r in recs}
                    _todo = [
                        k.split("|", 1)[1].lower()
                        for k in (kvstore.all_handoffs() or set())
                        if "|" in k and k.split("|", 1)[0].lower() == _cid_r.lower()
                    ]
                    _todo = [e for e in _todo if e and e not in _known]
                    if _todo:
                        _idx: dict[str, dict] = {}
                        for _src in (kvstore.recent_alerts(),
                                     kvstore.recent_actions(kvstore.MAX_LOG_ENTRIES)):
                            for _a in (_src or []):
                                _em = str(_a.get("prospect_email")
                                          or _a.get("from") or "").lower()
                                if _em and _em not in _idx and _a.get("reply"):
                                    _idx[_em] = _a
                        for _em in _todo:
                            _a = _idx.get(_em)
                            if not _a:
                                continue  # alerte trop ancienne → rien à reconstruire
                            _rec = _handoff_record("", _cid_r, _em, alert=_a)
                            _rec["at"] = str(_a.get("at") or _rec["at"])
                            _rec["backfilled"] = True
                            kvstore.add_handoff_record(_rec)
                            recs.append(_rec)
                except Exception:  # noqa: BLE001
                    pass
                recs.sort(key=lambda r: str(r.get("at") or ""), reverse=True)
                kvstore.log_action({
                    "at": _dt.now(_tz.utc).isoformat(),
                    "from": "(rapport)",
                    "subject": f"🤝 Mises en relation — {client.get('name', '')}",
                    "intent": "handoff_report",
                    "status": f"{len(recs)} mise(s) en relation pour "
                              f"{client.get('name', '')}",
                    "reply": "",
                    # LE RAPPORT N'EST PLUS STOCKÉ ICI (Rudy 01/12 : « marche pas »).
                    # Pour 49 fiches il pèse plusieurs centaines de Ko : la base
                    # refusait l'écriture, en silence, et rien ne s'affichait
                    # jamais. On ne garde qu'un marqueur ; le rapport est
                    # reconstruit à l'affichage depuis les fiches archivées.
                    "response": "",
                    "client_id": client.get("id"),
                })
        elif action == "monthly_report":
            # Génère un reporting mensuel copiable pour un client (30 j).
            from datetime import datetime as _dt, timezone as _tz
            cid = (form.get("client_id") or "").strip()
            clients = kvstore.get_clients()
            client = next((c for c in clients if c.get("id") == cid), None)
            if client is None and clients:
                client = clients[0]
            if client is not None:
                _post_client = client.get("id")
                # Filtre les actions sur ce client. Le compte PAR DÉFAUT est le
                # fourre-tout : il récupère tout ce qui n'est pas rattaché à un
                # autre client (indispensable pour l'historique sans client_id).
                triage = kvstore.get_triage()
                _def_cid = next((c.get("id") for c in clients if c.get("is_default")),
                                (clients[0].get("id") if clients else None))

                def _eff(a: dict) -> str | None:
                    aid = f"{a.get('at', '')}|{(a.get('from') or '').lower()}"
                    return triage.get(aid) or a.get("client_id") or _def_cid

                acts = kvstore.recent_actions(kvstore.MAX_LOG_ENTRIES)
                acts_c = [a for a in acts if _eff(a) == client.get("id")]
                g = _monthly_stats(acts_c)
                # Noms lisibles des campagnes (ID -> nom) pour que le bilan les
                # NOMME au lieu de rester générique. Cache KV déjà utilisé ailleurs.
                _cnames = {}
                try:
                    from src.manyreach import ManyReachClient as _MRC2
                    _ids = [str(k) for k in (g.get("by_campaign") or {}).keys()][:10]
                    _mc2 = _MRC2(timeout=6.0)
                    try:
                        for _cid in _ids:
                            _hit = kvstore.cache_get(f"mrcamp:v2:{_cid}")
                            if _hit and _hit != "-":
                                _cnames[_cid] = _hit
                                continue
                            try:
                                _d = _mc2.get_campaign(int(_cid))
                                _nm = (_d.get("name") if isinstance(_d, dict) else "") or ""
                            except Exception:  # noqa: BLE001
                                _nm = ""
                            kvstore.cache_set(f"mrcamp:v2:{_cid}", _nm or "-", 7 * 24 * 3600)
                            if _nm:
                                _cnames[_cid] = _nm
                    finally:
                        _mc2.close()
                except Exception:  # noqa: BLE001
                    _cnames = {}
                sections = _llm_report_sections(client, g, _cnames) or _report_sections(g)
                report_html = _report_html(client, g, sections)
                report_txt = _report_text(client, g, sections)
                tips = _llm_internal_tips(client, g) or _internal_tips(g)
                kvstore.log_action({
                    "at": _dt.now(_tz.utc).isoformat(),
                    "from": "(reporting)",
                    "subject": f"📊 Reporting mensuel — {client.get('name', '')}",
                    "intent": "monthly_report",
                    "status": f"Reporting généré pour {client.get('name', '')} "
                              f"({g['received']} réponses, {g['positive']} positives)",
                    "reply": report_txt,          # version texte (repli)
                    "response": report_html,      # version HTML jolie (email client)
                    "tips": tips,                 # conseils POUR RUDY (hors email client)
                    "client_id": client.get("id"),
                })
        elif action == "backfill_challenges":
            # Rattrapage : scanne les réponses récentes, détecte les challenges
            # antispam (MailInBlack & co) et les logue au KV → ils apparaissent
            # dans la section « Challenges antispam à valider ». Tourne CÔTÉ
            # VERCEL (le token KV d'écriture n'est jamais exporté en local).
            from datetime import datetime as _dt, timezone as _tz, timedelta as _td
            try:
                days = int(form.get("days", "14"))
            except ValueError:
                days = 14
            days = max(1, min(days, 30))
            n_found = 0
            status = "exécuté"
            _bf_prev_pages = os.environ.get("LIST_MAX_PAGES")
            _bf_stopped = False
            try:
                from src.manyreach import (
                    ManyReachClient, detect_antispam_challenge, extract_challenge_url,
                )
                cutoff = _dt.now(_tz.utc) - _td(days=days)
                # BORNE DE TEMPS (07/09) : 80 pages = 8000 replies. Sur un compte
                # actif, parcourir tout ca depasse le maxDuration Vercel (60 s)
                # et l'utilisateur recoit un 504 GATEWAY_TIMEOUT au lieu d'un
                # resultat. On s'arrete AVANT et on dit jusqu'ou on est alle.
                _bf_start = _time.time()
                _BF_BUDGET_S = 45.0
                _bf_stopped = False
                os.environ["LIST_MAX_PAGES"] = "80"  # backfill : on remonte plus loin
                seen_ch: set[str] = set()
                with ManyReachClient(timeout=8.0) as _mc:
                    for msg in _mc.list_replies(since=cutoff):
                        if _time.time() - _bf_start > _BF_BUDGET_S:
                            _bf_stopped = True
                            break
                        filt = detect_antispam_challenge(msg)
                        if not filt:
                            continue
                        key = (msg.from_email or "").lower().strip()
                        if not key or key in seen_ch:
                            continue
                        seen_ch.add(key)
                        url = ""
                        try:
                            url = extract_challenge_url(msg) or ""
                        except Exception:  # noqa: BLE001
                            pass
                        kvstore.log_action({
                            "at": msg.created_at.isoformat(),
                            "from": msg.from_email,
                            "subject": msg.subject,
                            "intent": "mailinblack_pending",
                            "status": f"challenge {filt} — validation à cliquer (backfill {days}j)",
                            "challenge_filter": filt,
                            "validation_url": url,
                            "destination_mailbox": msg.to_email,
                            "campaign_id": msg.campaign_id,
                            "reply": "",
                            "response": "",
                        })
                        n_found += 1
                status = f"{n_found} challenge(s) importé(s) sur {days} j"
                if _bf_stopped:
                    status += " — ARRÊTÉ avant la fin (limite de temps) : relance pour continuer"
            except Exception as e:  # noqa: BLE001
                import traceback
                status = f"erreur backfill ({e})"
                traceback.print_exc()
            finally:
                # LIST_MAX_PAGES est un env var GLOBAL au process. Sans cette
                # restauration, une instance "warm" gardait 80 pages pour toutes
                # les actions suivantes — un « Lancer maintenant » lance juste
                # apres listait 8000 replies et partait lui aussi en 504.
                if _bf_prev_pages is None:
                    os.environ.pop("LIST_MAX_PAGES", None)
                else:
                    os.environ["LIST_MAX_PAGES"] = _bf_prev_pages
            if kvstore.kv_available():
                kvstore.log_action({
                    "at": _dt.now(_tz.utc).isoformat(),
                    "from": "(manuel)",
                    "subject": "🛡 Importer les challenges",
                    "intent": "run_now",
                    "status": status,
                    "reply": "",
                    "response": "",
                })
        elif action == "blacklist_dead_cmaclim":
            # Blackliste EN UNE FOIS les cibles mortes du workspace Cmaclim :
            # domaines académies/gouv (émetteurs rejetés centralement, non-
            # acheteurs) + adresses prouvées invalides par NDR. Tourne côté
            # Vercel avec MANYREACH_API_KEY_CMACLIM. Idempotent : re-blacklister
            # une entrée déjà présente est sans effet.
            from datetime import datetime as _dt, timezone as _tz
            status = "exécuté"
            try:
                from src.manyreach import ManyReachClient, workspace_api_keys
                _keys = workspace_api_keys()
                _wkey = _keys.get("cmaclim")
                if not _wkey:
                    status = "erreur : MANYREACH_API_KEY_CMACLIM absente de l'environnement"
                else:
                    n_dom = n_em = 0
                    with ManyReachClient(api_key=_wkey, timeout=15.0) as _wc:
                        for i in range(0, len(CMACLIM_DEAD_DOMAINS), 25):
                            _wc.blacklist_domains(CMACLIM_DEAD_DOMAINS[i:i + 25])
                            n_dom += len(CMACLIM_DEAD_DOMAINS[i:i + 25])
                        for i in range(0, len(CMACLIM_DEAD_EMAILS), 25):
                            _wc.blacklist_emails(CMACLIM_DEAD_EMAILS[i:i + 25])
                            n_em += len(CMACLIM_DEAD_EMAILS[i:i + 25])
                    status = (f"{n_dom} domaines (académies + gouv) et {n_em} adresses "
                              f"invalides blacklistés sur le workspace Cmaclim")
            except Exception as e:  # noqa: BLE001
                import traceback
                status = f"erreur blacklist Cmaclim ({e})"
                traceback.print_exc()
            if kvstore.kv_available():
                kvstore.log_action({
                    "at": _dt.now(_tz.utc).isoformat(),
                    "from": "(manuel)",
                    "subject": "⛔ Blacklist cibles mortes Cmaclim",
                    "intent": "run_now",
                    "status": status,
                    "reply": "",
                    "response": "",
                })
        elif action == "save_settings":
            ov = kvstore.get_settings_overrides()
            sending = ov.get("sending", {})
            try:
                sending["allowed_hours"] = [int(form.get("hour_start", 9)), int(form.get("hour_end", 19))]
                sending["min_reply_age_minutes"] = int(form.get("min_age", 12))
            except ValueError:
                pass
            ov["sending"] = sending
            kvstore.set_settings_overrides(ov)
        # CLIC SANS RECHARGEMENT (Rudy 30/11 : « les suppressions sont trop
        # lentes »). Le ✕ attendait le rendu complet du tableau de bord, appels
        # ManyReach compris. La page retire la ligne tout de suite et n'attend
        # qu'un accusé de réception.
        if form.get("_ajax") == "1":
            if _ajax_echec:
                self.send_response(502)
            else:
                self.send_response(204)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        # redirect back to dashboard (en conservant la vue compte si pertinent)
        keyq = os.environ.get("DASHBOARD_KEY")
        loc = f"/?key={keyq}" if keyq else "/"
        if _post_client:
            loc += ("&" if "?" in loc else "?") + "client=" + urllib.parse.quote(_post_client)
        self.send_response(303)
        self.send_header("Location", loc)
        self.end_headers()

    def _send(self, status: int, content: str, html_: bool = False):
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8" if html_ else "text/plain; charset=utf-8")
        # Pas de cache navigateur sur le dashboard : on veut toujours la dernière
        # version (commit récent / fix / nouveau log) sans qu'un Ctrl+R suffise pas.
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        # Revue du 22/12 : la clé du tableau de bord est dans l'adresse. Aucun
        # lien sortant (fiche ManyReach, site d'un prospect) ne doit la
        # transmettre ; la page ne s'affiche pas non plus dans le cadre d'un
        # autre site (clic détourné sur « Unsubscribe », « Envoyer maquette »).
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(content.encode("utf-8"))
