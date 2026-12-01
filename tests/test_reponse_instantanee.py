# -*- coding: utf-8 -*-
"""Réponse arrivée quelques secondes après notre envoi = répondeur (Rudy, 01/12).

    « Lui n'aurait pas dû remonter mais simplement être lu pour capter deux
      nouvelles adresses email à potentiellement remettre dans des campagnes. »

« Hi, I am no longer working at …, please contact … + cc … for any inquiries »,
reçu TROIS SECONDES après notre email, est remonté en « demande d'infos ».
Les deux adresses, elles, avaient bien été reprises par Lead Finder.

Lance sans pytest :  python tests/test_reponse_instantanee.py
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
os.environ.setdefault("ANTHROPIC_API_KEY", "fake-for-test")
os.environ.setdefault("MANYREACH_API_KEY", "fake-for-test")

import run_bot  # noqa: E402

T0 = datetime(2026, 11, 30, 16, 7, 36, tzinfo=timezone.utc)
SRC = (ROOT / "scripts" / "run_bot.py").read_text(encoding="utf-8")


@dataclass
class _M:
    message_id: str
    created_at: datetime
    type: str


def test_trois_secondes_apres_notre_envoi_c_est_une_machine():
    r = _M("r1", T0 + timedelta(seconds=3), "Reply")
    assert run_bot._reponse_instantanee([_M("s1", T0, "Sent"), r], r) == 3


def test_une_reponse_humaine_rapide_n_est_pas_touchee():
    r = _M("r1", T0 + timedelta(seconds=95), "Reply")
    assert run_bot._reponse_instantanee([_M("s1", T0, "Sent"), r], r) is None


def test_au_milieu_d_un_echange_en_direct_on_ne_touche_a_rien():
    # Rudy répond à la main, le prospect répond 12 s plus tard : c'est un humain.
    ancien = _M("r0", T0 - timedelta(hours=1), "Reply")
    notre = _M("s2", T0, "SentManual")
    r = _M("r1", T0 + timedelta(seconds=12), "Reply")
    assert run_bot._reponse_instantanee([_M("s1", T0 - timedelta(days=1), "Sent"), ancien, notre, r], r) is None


def test_sans_envoi_connu_on_s_abstient():
    r = _M("r1", T0, "Reply")
    assert run_bot._reponse_instantanee([r], r) is None
    assert run_bot._reponse_instantanee(None, r) is None


def test_la_regle_met_sous_silence_sans_toucher_au_statut():
    i = SRC.index("elif _reponse_instantanee(thread, reply) is not None:")
    bloc = SRC[i:i + 1600]
    assert "_silence = " in bloc and 'log_entry["intent"] = "bounce_or_auto"' in bloc
    assert "update_prospect" not in bloc


def test_les_deux_adresses_restent_lisibles_pour_lead_finder():
    from src.recommandation import lire_recommandation
    corps = ("Hi, I am no longer working at Agence Exemple, please contact Leo@agence-exemple.com "
             "+ cc contact.exemple@gmail.com for any inquiries.<br><br>Have a nice day,<br>--<br>Jean")
    assert lire_recommandation(corps, "jean@agence-exemple.com") == ["leo@agence-exemple.com", "contact.exemple@gmail.com"]


if __name__ == "__main__":
    from tests._runner import main as _main
    _main(globals())
