# Notes des agents — Manyreach Answers

Entrées les plus récentes en tête. Aucune donnée de prospect ici : le dépôt est public.

## 22/12/2026 — revue (simplifier, sécurité, coûts, vitesse, conversion)

Rien n'a été poussé ni déployé. Tests : `python tests/run_all.py` (Python 3.14 de la machine,
qui a les dépendances sauf `fpdf`). Avant : 284 réussis, 8 échecs. Après : 293 réussis,
les 8 mêmes échecs (3 faute du module `fpdf` absent en local, 5 tests périmés sans lien
avec cette revue).

Corrigé (points restés ouverts depuis la revue du 02/12) :
- `src/securite.py` : une seule vérification du secret des crons, à temps constant, pour
  `/api/cron`, `/api/bumps`, `/api/spaces` et `/api/admin`. Sans `CRON_SECRET`, la route
  reste ouverte comme avant.
- `src/kvstore.is_enabled` : une coupure Redis ne fait plus repartir un bot en pause.
- `scripts/run_bumps.py` : `/api/bumps` respecte le bouton pause ; les relances promises
  comptent dans le plafond du jour et prennent un verrou avant l'envoi.
- `src/manyreach.est_tres_long_terme` : l'étiquette « pas de relance » bloque aussi la
  relance promise du bot (Lead Finder la respectait déjà, le bot non).
- `src/maquettes.envoyer_dues` : verrou atomique, une maquette ne part plus deux fois si
  deux passages se chevauchent.
- `scripts/run_bot.py` : une demande RGPD n'est plus tue comme un changement d'adresse ou
  un répondeur ; un STOP mêlé à un changement d'adresse sans autre adresse est appliqué.
- `api/index.py` : le tableau de bord envoie `Referrer-Policy: no-referrer` (la clé de
  l'adresse ne part plus vers les sites ouverts depuis la page), `X-Frame-Options: DENY`
  et `X-Content-Type-Options: nosniff`.
- Tests : `tests/test_revue_22_12.py`.

À décider par Rudy (rien de fait) :
- Modèles : `config/settings.yaml` impose encore `claude-haiku-4-5-20251001` au tri et aux
  brouillons simples, alors que le code est passé à Haiku 5.5 le 06/11. Le passage n'a
  donc jamais eu lieu pour le tri des réponses.
- Textes envoyés aux prospects : la relance promise (`src/bumps.PROMESSE`) et le prompt
  `src/prompts/draft.md` écrivent « Bonjour [prénom], » et la relance promise contient un
  tiret long.
- Alertes plus rapides : le délai « humain » de 12 à 37 minutes s'applique aussi aux
  leads chauds, qui ne demandent pas de réponse automatique.
- Secrets et données du dépôt public : action en attente, détail hors dépôt.
