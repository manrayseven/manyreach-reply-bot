"""Validations antispam relevées dans les boîtes d'envoi (16/12/2026)."""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import validations as v  # noqa: E402

T = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)


class _KV:
    def __init__(self):
        self.h, self.s = {}, {}

    def _cmd(self, c, cle, *a):
        if c == "HSET":
            self.h[a[0]] = a[1]
        elif c == "HDEL":
            self.h.pop(a[0], None)
        elif c == "HVALS":
            return list(self.h.values())
        elif c == "SET":
            self.s[cle] = a[0]
        elif c == "GET":
            return self.s.get(cle)


def _fiche(**k):
    return {"id": "a1", "filtre": "Buzzee", "contact": "x@exemple.fr", "boite": "b@exemple.com",
            "lien": "https://www.mail-buzzee.fr/authentification/?a=1",
            "recu_le": T.isoformat(), **k}


def test_liens_connus_seulement():
    assert v.lien_sur("https://app.mailinblack.com/x/invitation?id=1")
    assert v.lien_sur("http://captcha.security-mail.net/fr/captcha/1")
    assert not v.lien_sur("https://mailinblack.com.pirate.net/x")
    assert not v.lien_sur("https://faux-mailinblack.com/x")
    assert not v.lien_sur("javascript:alert(1)")
    assert v.nettoyer(_fiche(lien="https://pirate.net/"))["lien"] == ""


def test_signature():
    ts = str(int(T.timestamp()))
    s = v.signature("cle", ts, "corps")
    assert v.signature_valide("cle", ts, "corps", s, T)
    assert not v.signature_valide("cle", ts, "autre", s, T)
    assert not v.signature_valide("cle", ts, "corps", s, T + timedelta(minutes=6))
    assert not v.signature_valide("", ts, "corps", s, T)


def test_expires_disparaissent():
    kv, vrai = _KV(), v._kv
    v._kv = lambda: kv
    try:
        assert v.deposer([
            _fiche(),
            _fiche(id="a2", expire_le=(T + timedelta(hours=1)).isoformat()),
            _fiche(id="a3", expire_le=(T - timedelta(hours=1)).isoformat()),
            _fiche(id="a4", recu_le=(T - timedelta(days=20)).isoformat()),
            {"id": ""}, "n'importe quoi"], T) == 2
        assert {f["id"] for f in v.a_valider(T)} == {"a1", "a2"}
        v.deposer([], T + timedelta(hours=2))
        assert set(kv.h) == {"a1"}
        assert v.dernier_releve()
    finally:
        v._kv = vrai


def test_affichage_bouton_direct_et_echappement():
    from tests import test_render_smoke as smoke
    from api import index
    kv, vrai, vrai_index = _KV(), v._kv, index.kvstore
    now = datetime.now(timezone.utc).isoformat()
    kv.h = {"a1": json.dumps(_fiche(recu_le=now)),
            "a2": json.dumps(_fiche(id="a2", recu_le=now, lien="https://pirate.net/", contact="<script>x</script>"))}
    v._kv, index.kvstore = (lambda: kv), smoke._fake_kv([])
    try:
        page = index._render()
    finally:
        v._kv, index.kvstore = vrai, vrai_index
    assert "https://www.mail-buzzee.fr/authentification/?a=1" in page
    assert "x@exemple.fr" in page and "validation|a1" in page
    assert "pirate.net" not in page and "<script>x</script>" not in page


if __name__ == "__main__":
    from tests._runner import main
    main(dict(globals()))
