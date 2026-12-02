# -*- coding: utf-8 -*-
"""Bouton « Envoyer maquette » (Rudy, 30/11).

    « que ça récupère le lien html et que ça envoie en réponse (SEULEMENT 36 h
      après la réponse de l'utilisateur) la maquette avec ce message. Une fois
      que j'ai appuyé sur "Envoyer maquette", je veux que tu fermes la
      discussion dans le dashboard. »

Lance sans pytest :  python tests/test_maquettes_auto.py
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "api"))
os.environ.setdefault("ANTHROPIC_API_KEY", "fake-for-test")

from src import kvstore, maquettes  # noqa: E402

IDX = (ROOT / "api" / "index.py").read_text(encoding="utf-8")
UTC = timezone.utc


def _faux_kv():
    h: dict = {}
    v: dict = {}

    def _cmd(*a):
        op = a[0]
        if op == "HSET":
            h.setdefault(a[1], {})[a[2]] = a[3]; return 1
        if op == "HGET":
            return h.get(a[1], {}).get(a[2])
        if op == "HGETALL":
            d = h.get(a[1], {})
            out = []
            for k, x in d.items():
                out += [k, x]
            return out
        if op == "SET":
            v[a[1]] = a[2]; return "OK"
        if op == "GET":
            return v.get(a[1])
        return None
    return _cmd


class _KV:
    def __enter__(self):
        self.vrai = (kvstore._cmd, kvstore.kv_available)
        kvstore._cmd, kvstore.kv_available = _faux_kv(), (lambda: True)
        return self

    def __exit__(self, *_):
        kvstore._cmd, kvstore.kv_available = self.vrai


@dataclass
class _M:
    message_id: str
    created_at: datetime
    type: str
    body: str = ""


class _Client:
    def __init__(self, fil):
        self.fil, self.envois = fil, []

    def get_prospect_thread(self, _pid):
        return list(self.fil)

    def get_prospect(self, _pid):
        return None

    def find_prospect_by_email(self, _em):
        return None

    def send_reply(self, mid, body):
        self.envois.append((mid, body))
        return {"ok": True}


# ── 36 h, jours ouvrés, en journée ─────────────────────────────────────────
def test_trente_six_heures_apres_la_reponse():
    # Lundi 30/11 10:38 Paris (09:38 UTC) -> mardi 22:38 -> mercredi 9 h Paris.
    e = maquettes.echeance(datetime(2026, 11, 30, 9, 38, tzinfo=UTC))
    p = e.astimezone(maquettes.PARIS)
    assert (p.weekday(), p.hour, p.minute) == (2, 9, 0), p


def test_jamais_le_week_end():
    # Jeudi 15 h Paris -> samedi 3 h -> lundi 9 h.
    e = maquettes.echeance(datetime(2026, 11, 26, 14, 0, tzinfo=UTC))
    p = e.astimezone(maquettes.PARIS)
    assert (p.weekday(), p.hour) == (0, 9), p


def test_en_journee_l_heure_est_tenue():
    # Lundi 8 h UTC -> mardi 20 h UTC = 21 h Paris -> mercredi 9 h ; lundi 2 h UTC -> mardi 15 h Paris.
    e = maquettes.echeance(datetime(2026, 11, 30, 2, 0, tzinfo=UTC))
    p = e.astimezone(maquettes.PARIS)
    assert (p.weekday(), p.hour) == (1, 15), p


# ── Le message de Rudy, mot pour mot ───────────────────────────────────────
def test_message_avec_lien_et_sans_tarifs_par_defaut():
    t = maquettes.texte("https://x.fr/m.html")
    assert t.startswith("Bonjour,\n\nVoici la première version de votre nouveau site : https://x.fr/m.html")
    assert "89 € HT" not in t
    assert t.rstrip().endswith("Bien à vous,\nRudy Viard")
    h = maquettes.corps_html("https://x.fr/m.html")
    assert '<a href="https://x.fr/m.html">' in h and "<p>Bonjour,</p>" in h


def test_tarifs_seulement_si_demandes():
    t = maquettes.texte("https://x.fr/m.html", prix=True)
    assert "Sans apport : 89 € HT par mois pendant 36 mois" in t
    assert "Création : 990 € HT, une fois." in t
    # Les tarifs passent avant « La maquette restera visible ».
    assert t.index("990 €") < t.index("La maquette restera visible 3 jours")


# ── Signature des échanges avec le PC ──────────────────────────────────────
def test_signature():
    now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    ts = str(int(now.timestamp()))
    s = maquettes.signature("cle", ts, '{"a":1}')
    assert maquettes.signature_valide("cle", ts, '{"a":1}', s, maintenant=now)
    assert not maquettes.signature_valide("autre", ts, '{"a":1}', s, maintenant=now)
    assert not maquettes.signature_valide("cle", ts, '{"a":2}', s, maintenant=now)
    assert not maquettes.signature_valide("cle", ts, '{"a":1}', s, maintenant=now + timedelta(minutes=10))


# ── File : demande, fabrication, limites du PC ─────────────────────────────
def test_le_pc_ne_peut_ni_envoyer_ni_rouvrir():
    with _KV():
        maquettes.demander("P@X.fr", {"prospect_id": "12"})
        assert maquettes.fiche("p@x.fr")["etat"] == "demandee"
        # Double clic : pas de seconde demande.
        maquettes.demander("p@x.fr", {"prospect_id": "99"})
        assert maquettes.fiche("p@x.fr")["prospect_id"] == "12"
        f = maquettes.maj("p@x.fr", {"etat": "envoyee"}, depuis_pc=True)
        assert f["etat"] == "demandee"
        f = maquettes.maj("p@x.fr", {"etat": "prete", "lien": "http://pas-https"}, depuis_pc=True)
        assert f["etat"] == "echec"
        f = maquettes.maj("p@x.fr", {"etat": "prete", "lien": "https://ok/m.html", "prix": True}, depuis_pc=True)
        assert f["etat"] == "prete"
        maquettes.annuler("p@x.fr")
        f = maquettes.maj("p@x.fr", {"etat": "prete"}, depuis_pc=True)
        assert f["etat"] == "annulee"


def test_a_fabriquer():
    now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    vieux = (now - timedelta(hours=4)).isoformat()
    frais = (now - timedelta(minutes=5)).isoformat()
    fiches = [
        {"email": "a", "etat": "demandee", "demandee_le": frais},
        {"email": "b", "etat": "en_cours", "maj_le": frais, "essais": 1},
        {"email": "c", "etat": "en_cours", "maj_le": vieux, "essais": 1},
        {"email": "d", "etat": "echec", "maj_le": vieux, "essais": 3},
        {"email": "e", "etat": "echec", "maj_le": vieux, "essais": 1},
        {"email": "f", "etat": "prete", "maj_le": vieux},
    ]
    assert sorted(f["email"] for f in maquettes.a_fabriquer(fiches, now)) == ["a", "c", "e"]


# ── Envoi par le cron ──────────────────────────────────────────────────────
def _prete(**k):
    f = {"email": "p@x.fr", "prospect_id": 1, "etat": "prete", "lien": "https://wp/m.html",
         "demandee_le": "2026-11-30T09:40:00+00:00"}
    f.update(k)
    return f


def test_pas_avant_36_heures():
    reponse = datetime(2026, 11, 30, 9, 38, tzinfo=UTC)
    cli = _Client([_M("r1", reponse, "Reply", "ok")])
    notes = {}
    r = maquettes.traiter(_prete(), cli, maintenant=reponse + timedelta(hours=20),
                          ecrire=lambda em, ch: notes.update(ch))
    assert r == "attend" and not cli.envois
    assert notes["echeance"].startswith("2026-12-02T08:00")  # mercredi 9 h Paris


def test_envoi_a_l_heure_sur_la_derniere_reponse():
    reponse = datetime(2026, 11, 30, 9, 38, tzinfo=UTC)
    cli = _Client([_M("r0", reponse - timedelta(days=3), "Reply"), _M("s1", reponse - timedelta(days=1), "SentManual"),
                   _M("r1", reponse, "Reply", "le site me parait clair")])
    notes = {}
    r = maquettes.traiter(_prete(prix=True), cli, maintenant=datetime(2026, 12, 2, 8, 5, tzinfo=UTC),
                          ecrire=lambda em, ch: notes.update(ch))
    assert r == "envoyée", r
    assert cli.envois[0][0] == "r1"
    assert "https://wp/m.html" in cli.envois[0][1] and "990 €" in cli.envois[0][1]
    assert notes["etat"] == "envoyee"


def test_une_nouvelle_reponse_repousse_l_envoi():
    reponse = datetime(2026, 11, 30, 9, 38, tzinfo=UTC)
    cli = _Client([_M("r1", reponse, "Reply"), _M("r2", reponse + timedelta(hours=30), "Reply", "autre remarque")])
    r = maquettes.traiter(_prete(), cli, maintenant=datetime(2026, 12, 2, 8, 5, tzinfo=UTC),
                          ecrire=lambda em, ch: None)
    assert r == "attend" and not cli.envois


def test_jamais_deux_fois():
    reponse = datetime(2026, 11, 30, 9, 38, tzinfo=UTC)
    cli = _Client([_M("r1", reponse, "Reply"),
                   _M("s9", reponse + timedelta(hours=1), "SentManual", 'voici <a href="https://wp/m.html">')])
    notes = {}
    r = maquettes.traiter(_prete(etat="envoi"), cli, maintenant=datetime(2026, 12, 2, 8, 5, tzinfo=UTC),
                          ecrire=lambda em, ch: notes.update(ch))
    assert r == "déjà envoyée" and not cli.envois and notes["etat"] == "envoyee"


def test_le_cron_ne_s_occupe_que_de_ce_qui_peut_partir():
    now = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    fiches = [
        _prete(email="a", echeance=(now + timedelta(hours=5)).isoformat(), echeance_vue_le=now.isoformat()),
        _prete(email="b", echeance=(now - timedelta(minutes=1)).isoformat(), echeance_vue_le=now.isoformat()),
        _prete(email="c"),
        {"email": "d", "etat": "demandee"},
    ]
    assert [f["email"] for f in maquettes.dues_possibles(fiches, now)] == ["b", "c"]


# ── Tableau de bord ────────────────────────────────────────────────────────
def test_le_bouton_ferme_la_discussion_et_le_clic_est_instantane():
    i = IDX.index('elif action == "demande_maquette":')
    bloc = IDX[i:i + 1200]
    assert "_maq.demander(" in bloc and "kvstore.dismiss_alert(" in bloc
    assert 'if form.get("_ajax") == "1":' in IDX and "send_response(204)" in IDX
    assert "dismiss_alert:1" in IDX
    # Boutons : emplacements fixes d'une fiche à l'autre, jamais de défilement horizontal (30/11).
    assert 'class="alert-actions"' in IDX and "overflow-x:auto" not in IDX.split(".alert-actions{{")[0][-400:]
    i2 = IDX.index('<div class="alert-actions">')
    rangee = IDX[i2:i2 + 900]
    ordre = ["{mr_link_html}", "{mise_en_relation}", "{ai_close_btn}", "{maquette_btn}", "{lecon_btn}", "dismiss_alert"]
    pos = [rangee.index(x) for x in ordre]
    assert pos == sorted(pos), pos


def test_rendu_avec_bouton_et_carte():
    sys.path.insert(0, str(ROOT / "tests"))
    import index
    from test_render_smoke import _fake_kv  # noqa: PLC0415

    now = datetime.now(UTC)
    alerte = {
        "at": (now - timedelta(minutes=30)).isoformat(), "reply_at": (now - timedelta(hours=1)).isoformat(),
        "from": "bateau@exemple.fr", "prospect_email": "bateau@exemple.fr", "subject": "Re: maquette",
        "intent": "interested_warm", "status": "🔔 ALERTE — à traiter dashboard",
        "reply": "Le site me parait clair, quelques remarques.", "response": "",
        "campaign_id": "1", "client_id": "cli1", "message_id": "m-9", "prospect_id": 42,
    }
    fake = _fake_kv([alerte])
    cmd = _faux_kv()
    fake._cmd = cmd
    cmd("HSET", maquettes.CLE, "deja@exemple.fr", json.dumps(
        {"email": "deja@exemple.fr", "etat": "prete", "lien": "https://wp/d.html",
         "echeance": now.isoformat(), "demandee_le": now.isoformat()}))
    vrai_idx, vrai_mod = index.kvstore, (kvstore._cmd, kvstore.kv_available)
    index.kvstore = fake
    kvstore._cmd, kvstore.kv_available = cmd, (lambda: True)
    try:
        page = index._render()
    finally:
        index.kvstore = vrai_idx
        kvstore._cmd, kvstore.kv_available = vrai_mod
    assert "🎨 Envoyer maquette" in page
    assert 'name="prospect_id" value="42"' in page and 'name="message_id" value="m-9"' in page
    assert "🎨 Maquettes" in page and "prête, envoi programmé" in page
    assert "https://wp/d.html" in page


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT / "tests"))
    from tests._runner import main as _main
    _main(globals())
