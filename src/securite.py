"""Contrôle d'accès des routes appelées par les crons (revue du 22/12).

Les quatre routes /api/cron, /api/bumps, /api/spaces et /api/admin faisaient
chacune leur propre comparaison de l'en-tête Authorization ; trois d'entre
elles avec `!=`, qui s'arrête au premier caractère faux et laisse deviner le
secret en mesurant le délai. Une seule fonction, à temps constant.

Comportement inchangé : si CRON_SECRET n'est pas défini, la route reste
ouverte (c'est ce que faisait le code ; le fermer demande de vérifier d'abord
que le cron externe envoie bien l'en-tête).
"""
from __future__ import annotations

import hmac
import os


def cron_autorise(authorization: str | None) -> bool:
    """True si l'en-tête `Authorization` porte le bon `Bearer <CRON_SECRET>`."""
    secret = os.environ.get("CRON_SECRET")
    if not secret:
        return True
    return hmac.compare_digest(
        (authorization or "").encode("utf-8"),
        f"Bearer {secret}".encode("utf-8"),
    )
