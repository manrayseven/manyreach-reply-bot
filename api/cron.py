"""Vercel Cron entry point — exécute le bot une fois.

Déclenché périodiquement par Vercel Cron (ou un cron externe type cron-job.org)
qui fait un GET sur /api/cron. Réutilise tout le code existant (scripts/run_bot).

Sécurité : si CRON_SECRET est défini, exige l'en-tête Authorization: Bearer <secret>
(Vercel Cron l'envoie automatiquement).
"""
from http.server import BaseHTTPRequestHandler
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))


# Les ESPACES (workspaces ManyReach) ont leur propre cle API, donc leur propre
# passage du bot. Plutot que d'exiger un second cron, on l'intercale ici, au plus
# une fois toutes les SPACES_EVERY_MIN minutes. Leur temps est RESERVE A L'AVANCE
# sur le budget du passage principal : ajouter un passage APRES coup ferait
# depasser le timeout de 30 s du cron externe. On dedie donc un tour entier aux
# espaces plutot que de partager l'enveloppe.
# 30 -> 20 (Rudy 30/10) : combine au partage egal du budget (src/spaces.py),
# chaque espace est desormais servi toutes les ~20 min au lieu d'une fois par
# heure. Le compte principal perd un tour sur quatre environ.
SPACES_EVERY_MIN = float(os.environ.get("SPACES_EVERY_MIN", "20"))
CRON_ENVELOPE_S = 26.0    # enveloppe totale visee (cron externe : timeout 30 s)


def _spaces_due() -> bool:
    """True s'il existe au moins un espace configure ET que le dernier passage
    date de plus de SPACES_EVERY_MIN. Sur erreur : False (on ne penalise jamais
    le passage principal a cause des espaces)."""
    try:
        from src.spaces import list_spaces
        if not list_spaces():
            return False
        from datetime import datetime, timezone
        from src import kvstore
        if not kvstore.kv_available():
            return True
        raw = kvstore.get_spaces_last_run()
        if not raw:
            return True
        at = json.loads(raw).get("at")
        if not at:
            return True
        age_min = (datetime.now(timezone.utc) - datetime.fromisoformat(at)).total_seconds() / 60.0
        return age_min >= SPACES_EVERY_MIN
    except Exception:  # noqa: BLE001
        return False


# LES RELANCES N'ONT JAMAIS EU DE CRON (constate le 19/11 avec Rudy : la liste
# cron-job.org ne contient que /api/cron et un job Grow Pulser). /api/bumps
# existe depuis des mois et personne ne l'appelle — d'ou 10 relances parties
# pour 149 dues. Exiger un second job, c'est exiger qu'on y repense : on
# intercale donc ici, comme les espaces et le rattrapage, au plus une fois par
# heure. Plus rien a configurer, plus rien a oublier.
BUMPS_EVERY_MIN = float(os.environ.get("BUMPS_EVERY_MIN", "60"))


def _bumps_due() -> bool:
    """True si aucun passage de relance depuis BUMPS_EVERY_MIN.

    Sans KV on s'abstient : le plafond journalier vit la-bas, et relancer sans
    plafond est precisement ce qu'il ne faut pas faire.
    """
    try:
        from src import kvstore
        # Bot mis en pause au tableau de bord : aucune relance ne part non plus.
        if not kvstore.kv_available() or not kvstore.is_enabled():
            return False
        from datetime import datetime, timezone
        at = (kvstore.get_bump_run() or {}).get("at")
        if not at:
            return True
        age_min = (datetime.now(timezone.utc)
                   - datetime.fromisoformat(at)).total_seconds() / 60.0
        return age_min >= BUMPS_EVERY_MIN
    except Exception:  # noqa: BLE001
        return False


def _maquettes_dues() -> bool:
    """Une maquette prete attend son envoi (bouton « Envoyer maquette », 30/11).
    Lecture KV seule, sans appel ManyReach : ne coute rien quand la file est vide."""
    try:
        from src import kvstore, maquettes
        if not kvstore.is_enabled():   # bot en pause : rien ne part
            return False
        return bool(maquettes.dues_possibles(maquettes.toutes()))
    except Exception:  # noqa: BLE001
        return False


def _rattrapage_due() -> bool:
    try:
        sys.path.insert(0, str(ROOT / "api"))
        from rattrapage import rattrapage_du
        return rattrapage_du()
    except Exception:  # noqa: BLE001
        return False


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        secret = os.environ.get("CRON_SECRET")
        auth = self.headers.get("Authorization", "")
        if secret and auth != f"Bearer {secret}":
            self._json(401, {"ok": False, "error": "unauthorized"})
            return

        # FS read-only sur Vercel sauf /tmp
        os.environ.setdefault("LOG_DIR", "/tmp/mr-logs")
        # Budget de temps serré : on vise < 28s pour que cron-job.org (timeout 30s)
        # reçoive un "Succès" et que set_last_run tourne toujours. Listing borné à
        # 2 pages (LIST_MAX_PAGES) → phase liste rapide.
        os.environ.setdefault("RUN_BUDGET_SECONDS", "26")
        # ANTI-FAMINE (incident 26/08) : avec 2 pages on ne voyait que les 200
        # replies les plus RECENTS. Au volume actuel (~25 replies/h), toute reponse
        # non traitee dans les ~8 h sortait definitivement de la fenetre et n'etait
        # JAMAIS traitee (cas aline.kinesio39 : 481 replies arrives apres le sien,
        # repondu hors fenetre a 22h58 puis perdu). La phase de listing est tres
        # rapide (~0,2 s/page mesure) : on passe a 8 pages = 800 replies (~32 h de
        # volume). Le tri FIFO (le plus ANCIEN d'abord) fait le reste.
        # 08/10 : 8 → 4 pages. Le balayage par STATUT (run_bot) garantit
        # desormais qu'aucune reponse CLASSEE par ManyReach ne peut sortir de la
        # file, quel que soit le volume de bounces — c'est lui qui remplace les
        # 8 pages. Le listing par recence ne sert plus qu'a attraper les reponses
        # que ManyReach n'a pas encore classees (quelques minutes) : 400 replies
        # suffisent largement, et les 4 appels economises (~0,8 s) repartent dans
        # le budget d'iterations lourdes, qui est la vraie ressource rare.
        os.environ.setdefault("LIST_MAX_PAGES", "4")
        result: dict = {"ok": True}
        try:
            import run_bot  # scripts/run_bot.py

            # Quota d'itérations LOURDES (draft+send Sonnet). Chaque heavy ~12s →
            # avec budget 26s on en fait 1-2 par run. Cron 5 min = 12-24/h en
            # autonome. La file FIFO garantit que rien ne starve (le plus vieux
            # non-répondu passe toujours en premier). --since-days 1 = moins de
            # data à lister (plus rapide). Au-delà : bouton "Pour cet email".
            # Quota augmenté : 6 → 20 pour résorber un backlog rapidement.
            # FENÊTRE : since-days 10 (au lieu de 2). CRITIQUE — avec une fenêtre
            # de 2j, tout reply de plus de 2 jours n'était JAMAIS listé donc ni
            # répondu ni alerté (cause des négatifs sans réponse + alertes ratées
            # vues le 2026-06-15 : replies du 8-12 juin jamais traités). Le
            # pré-filtre MGET (bot:processed:*) + l'idempotence thread font qu'un
            # reply déjà géré est sauté instantanément → élargir la fenêtre est
            # sûr, ça ne re-traite rien, ça rattrape juste les oubliés.
            limit = os.environ.get("CRON_LIMIT", "20")
            since_days = os.environ.get("CRON_SINCE_DAYS", "10")
            sys.argv = [
                "run_bot",
                "--no-dry-run",
                "--limit", limit,
                "--since-days", since_days,
            ]
            if _maquettes_dues():
                # TOUR DEDIE AUX MAQUETTES : rare (quelques-unes par semaine) et
                # promis a heure fixe (36 h apres la reponse du prospect). Le
                # tour ne fait rien de plus que verifier l'heure tant qu'elle
                # n'est pas venue, une fois toutes les 2 h par maquette.
                from src import maquettes
                from src.manyreach import ManyReachClient
                with ManyReachClient() as _mrq:
                    result["maquettes"] = maquettes.envoyer_dues(_mrq, budget_s=CRON_ENVELOPE_S - 4)
                result["main"] = "saute (tour dedie aux maquettes)"
            elif _spaces_due():
                # TOUR DEDIE AUX ESPACES : on ne lance PAS le passage principal.
                # Partager l'enveloppe entre les deux ne marche pas — mesure le
                # 06/09 : le passage principal la consomme entierement et les
                # espaces ressortaient systematiquement "reporte (budget temps)",
                # donc jamais traites. Le compte principal reprend au tour
                # suivant (5 min) et la file FIFO, qui part du plus ancien,
                # garantit que rien n'est perdu. L'indicateur de fraicheur reste
                # juste : le passage espace appelle set_last_run lui aussi.
                from src.spaces import run_spaces
                result["spaces"] = run_spaces(total_budget_s=CRON_ENVELOPE_S)
                result["main"] = "saute (tour dedie aux espaces)"
            elif _rattrapage_due():
                # TOUR DEDIE AU RATTRAPAGE (incident 12-13/11, api/rattrapage.py) :
                # au plus un tour toutes les 9 min, et seulement tant que la
                # liste n'est pas epuisee.
                from rattrapage import run_rattrapage
                result["rattrapage"] = run_rattrapage(enveloppe_s=CRON_ENVELOPE_S - 2)
                result["main"] = "saute (tour dedie au rattrapage)"
            elif _bumps_due():
                # TOUR DEDIE AUX RELANCES, en dernier dans l'ordre de priorite :
                # au plus un tour sur douze, et jamais au detriment des reponses
                # entrantes, qui passent avant tout le reste.
                import run_bumps  # scripts/run_bumps.py
                os.environ.setdefault("BUMPS_BUDGET_SECONDS", "22")
                _argv = sys.argv
                try:
                    sys.argv = ["run_bumps", "--no-dry-run", "--limit",
                                os.environ.get("BUMPS_LIMIT", "60")]
                    result["bumps"] = run_bumps.main()
                except Exception as _be:  # noqa: BLE001
                    # Un echec ne doit pas devenir une boucle : sans trace, le
                    # passage resterait « du » et prendrait un tour toutes les
                    # 5 minutes, indefiniment, au detriment des reponses.
                    result["bumps"] = f"erreur: {str(_be)[:200]}"
                    try:
                        from datetime import datetime as _d, timezone as _t
                        from src import kvstore as _kv
                        _kv.set_bump_run({"at": _d.now(_t.utc).isoformat(),
                                          "motif": f"erreur: {str(_be)[:120]}",
                                          "examines": 0, "envoyees": 0})
                    except Exception:  # noqa: BLE001
                        pass
                finally:
                    sys.argv = _argv
                result["main"] = "saute (tour dedie aux relances)"
            else:
                result["exit_code"] = run_bot.main()
        except SystemExit as e:
            result["exit_code"] = e.code
        except Exception as e:  # noqa: BLE001
            import traceback
            result = {"ok": False, "error": str(e), "trace": traceback.format_exc()[-1500:]}
        self._json(200, result)

    def _json(self, status: int, payload: dict):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)
