# -*- coding: utf-8 -*-
"""Revue du 22/12 : points restés ouverts depuis la revue du 02/12.

1. Routes des crons : comparaison du secret à temps constant, une seule fonction.
2. Coupure Redis : un bot en pause ne repart plus tout seul.
3. /api/bumps respecte le bouton pause.
4. Relances promises : comptées dans le plafond du jour, verrou contre le double envoi.
5. Maquettes : verrou atomique entre deux passages.
6. Une demande RGPD, ou un STOP sans nouvelle adresse, n'est plus tu comme un
   changement d'adresse.
7. Tableau de bord : la clé de l'adresse ne fuit pas par les liens sortants.

Lance sans pytest :  python tests/test_revue_22_12.py
"""
from __future__ import annotations

import io
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "api"))
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))
os.environ.setdefault("ANTHROPIC_API_KEY", "fake-for-test")
os.environ.setdefault("MANYREACH_API_KEY", "fake-for-test")

RUN_BOT = (ROOT / "scripts" / "run_bot.py").read_text(encoding="utf-8")
RUN_BUMPS = (ROOT / "scripts" / "run_bumps.py").read_text(encoding="utf-8")


def test_secret_du_cron_compare_a_temps_constant():
    from src.securite import cron_autorise
    avant = os.environ.pop("CRON_SECRET", None)
    try:
        assert cron_autorise("")  # pas de secret configuré : comportement inchangé
        os.environ["CRON_SECRET"] = "s3cret"
        assert cron_autorise("Bearer s3cret")
        assert not cron_autorise("Bearer s3cre")
        assert not cron_autorise("")
        assert not cron_autorise(None)
    finally:
        os.environ.pop("CRON_SECRET", None)
        if avant is not None:
            os.environ["CRON_SECRET"] = avant
    for f in ("cron.py", "bumps.py", "spaces.py", "admin.py"):
        src = (ROOT / "api" / f).read_text(encoding="utf-8")
        assert "cron_autorise(" in src, f
        assert 'auth != f"Bearer' not in src, f


def test_coupure_redis_ne_relance_pas_un_bot_en_pause():
    from src import kvstore
    vrai = kvstore._cmd

    def _panne(*_a):
        kvstore._ETAT.erreur = True
        return None

    def _absente(*_a):
        kvstore._ETAT.erreur = False
        return None

    try:
        kvstore._cmd = _panne
        assert kvstore.is_enabled() is False
        kvstore._cmd = _absente
        assert kvstore.is_enabled() is True          # clé jamais posée : marche
        kvstore._cmd = lambda *_a: "0"
        assert kvstore.is_enabled() is False
        kvstore._cmd = lambda *_a: "1"
        assert kvstore.is_enabled() is True
    finally:
        kvstore._cmd = vrai
        kvstore._ETAT.erreur = False


def test_api_bumps_respecte_la_pause():
    import run_bumps

    class _Interdit:
        def __init__(self, *a, **k):
            raise AssertionError("ManyReach ne doit pas être appelé quand le bot est en pause")

    sauve = (run_bumps.load_dotenv, run_bumps.ManyReachClient,
             run_bumps.kvstore.kv_available, run_bumps.kvstore.is_enabled, sys.argv)
    try:
        run_bumps.load_dotenv = lambda *a, **k: None   # jamais les vraies clés en test
        run_bumps.ManyReachClient = _Interdit
        run_bumps.kvstore.kv_available = lambda: True
        run_bumps.kvstore.is_enabled = lambda *a, **k: False
        sys.argv = ["run_bumps", "--no-dry-run"]
        assert run_bumps.main() == 0
    finally:
        (run_bumps.load_dotenv, run_bumps.ManyReachClient,
         run_bumps.kvstore.kv_available, run_bumps.kvstore.is_enabled, sys.argv) = sauve


def test_relance_promise_comptee_et_verrouillee():
    debut = RUN_BUMPS.index("for rdv in a_voir:")
    fin = RUN_BUMPS.index("if n_annulees:", debut)
    bloc = RUN_BUMPS[debut:fin]
    verrou = bloc.index('acquire_send_lock(f"promesse:{email}"')
    envoi = bloc.index("mr.send_reply(")
    compte = bloc.index("kvstore.add_bump_sent(jour)")
    assert verrou < envoi < compte


def test_etiquette_pas_de_relance_bloque_la_relance_promise():
    from src.manyreach import ManyReachClient

    def _client(titres):
        mr = ManyReachClient.__new__(ManyReachClient)
        mr.prospect_tag_titles = lambda _pid: titres  # type: ignore[method-assign]
        return mr

    assert _client(["Pas de relance"]).est_tres_long_terme(1) is True
    assert _client(["pas_de_relance"]).est_tres_long_terme(1) is True
    assert _client(["Très long terme"]).est_tres_long_terme(1) is True
    assert _client(["relance 2"]).est_tres_long_terme(1) is False


def test_maquette_verrouillee_n_est_pas_traitee_deux_fois():
    from src import maquettes

    class _KV:
        def acquire_send_lock(self, cle, ttl_seconds=0):
            assert cle == "maquette:a@exemple.fr"
            return False

    appels = []
    sauve = (maquettes.toutes, maquettes.dues_possibles, maquettes._kv, maquettes.traiter)
    try:
        maquettes.toutes = lambda: [{"email": "a@exemple.fr"}]
        maquettes.dues_possibles = lambda fiches, *a, **k: fiches
        maquettes._kv = lambda: _KV()
        maquettes.traiter = lambda f, c, *a, **k: appels.append(f) or "envoyée"
        bilan = maquettes.envoyer_dues(object())
    finally:
        maquettes.toutes, maquettes.dues_possibles, maquettes._kv, maquettes.traiter = sauve
    assert appels == []
    assert bilan["a@exemple.fr"].startswith("déjà en cours")


def test_stop_sans_nouvelle_adresse_n_est_plus_tu():
    import run_bot
    exp = "contact@exemple.fr"
    # Arrêt demandé, aucune adresse de relais : la demande doit être appliquée.
    assert run_bot._arret_sans_relais(
        "Cette adresse n'est plus consultée, merci de ne plus nous écrire.", exp)
    assert run_bot._arret_sans_relais(
        "M. Durand ne fait plus partie de la société. Merci de nous désinscrire.", exp)
    # Nouvelle adresse donnée : Lead Finder fait la bascule, on se tait comme avant.
    assert not run_bot._arret_sans_relais(
        "Ne plus écrire ici, écrivez désormais à accueil@exemple.fr", exp)
    # Pas de demande d'arrêt : changement d'adresse ordinaire, inchangé.
    assert not run_bot._arret_sans_relais(
        "Notre adresse a changé, écrivez désormais à accueil@exemple.fr", exp)
    assert not run_bot._arret_sans_relais("Cette boîte mail n'est plus relevée.", exp)


def test_rgpd_et_stop_passent_avant_le_silence():
    i = RUN_BOT.index("_silence = None")
    avant = RUN_BOT[i - 6000:i]
    apres = RUN_BOT[i:i + 400]
    # Relu APRÈS la récupération du corps complet (fullBodies).
    assert avant.index("_full = mr.fetch_full_body(") < avant.index(
        "_legal = _legal or is_legal_request(_clean_check")
    assert "_arret = _arret_sans_relais(_clean_check, reply.from_email" in avant
    assert apres.index("if _legal:") < apres.index("_ADDRESS_CHANGE_RE.search(_clean_check) and not _arret:")


def test_le_tableau_de_bord_ne_transmet_pas_sa_cle():
    import index

    class _H(index.handler):
        def __init__(self):  # pas de socket
            self.wfile, self.entetes = io.BytesIO(), {}

        def send_response(self, *_):
            pass

        def send_header(self, k, v):
            self.entetes[k] = v

        def end_headers(self):
            pass

    h = _H()
    h._send(200, "<p>ok</p>", html_=True)
    assert h.entetes["Referrer-Policy"] == "no-referrer"
    assert h.entetes["X-Frame-Options"] == "DENY"
    assert h.entetes["X-Content-Type-Options"] == "nosniff"


if __name__ == "__main__":
    from tests._runner import run
    sys.exit(1 if run(globals()) else 0)
