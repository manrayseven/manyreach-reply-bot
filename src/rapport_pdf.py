# -*- coding: utf-8 -*-
"""Rapport des mises en relation en vrai fichier PDF (Rudy, 01/12).

    « Le bouton "rapport complet" ne permet pas de download le pdf. »

Le bouton « PDF » ouvrait la fenêtre d'impression du navigateur : il fallait
y choisir soi-même « Enregistrer au format PDF », et un bloqueur de fenêtres
suffisait à ce qu'il ne se passe rien. Ici le serveur fabrique le fichier, et
le navigateur le télécharge comme n'importe quelle pièce jointe.

Même contenu que le rapport affiché (api/index._handoff_report_html) :
synthèse, puis mois par mois, chaque fiche avec la conversation complète.
Texte réel (sélectionnable), police libre DejaVu embarquée (src/polices).
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

POLICES = Path(__file__).resolve().parent / "polices"
MOIS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
        "septembre", "octobre", "novembre", "décembre"]

ENCRE = (43, 40, 35)
GRIS = (140, 134, 120)
OR = (160, 117, 32)
VERT = (13, 122, 95)
SABLE = (250, 245, 233)
TRAIT = (231, 221, 196)


def _propre(s) -> str:
    """Texte lisible par la police : entités décodées, émojis et caractères
    de contrôle retirés (DejaVu n'a pas les émojis : ils sortiraient en carrés)."""
    try:
        from src.classifier import readable_text
        t = readable_text(str(s or ""))
    except Exception:  # noqa: BLE001
        t = str(s or "")
    t = t.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ").replace(" ", " ")
    t = re.sub(r"[​-‏ - ⁠︀-️﻿]", "", t)
    t = "".join(c for c in t if c == "\n" or (ord(c) >= 32 and ord(c) <= 0xFFFF
                                              and not 0xD800 <= ord(c) <= 0xDFFF
                                              and not 0x2600 <= ord(c) <= 0x27BF
                                              and not 0x2B00 <= ord(c) <= 0x2BFF))
    t = re.sub(r"[ ]{2,}", " ", t)
    return re.sub(r"\n{3,}", "\n\n", t).strip()


def _mois(iso: str) -> tuple[str, str]:
    try:
        d = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return "0000-00", "Date inconnue"
    return f"{d.year}-{d.month:02d}", f"{MOIS[d.month - 1].capitalize()} {d.year}"


def _jour(iso: str) -> str:
    try:
        d = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return ""
    return f"{d.day}{'er' if d.day == 1 else ''} {MOIS[d.month - 1]} {d.year}"


def _conversation(r: dict) -> list[dict]:
    """La conversation, sans les relances identiques répétées (même règle que
    le rapport affiché)."""
    vus, out = set(), []
    for h in (r.get("history") or []):
        norme = " ".join(str(h.get("text") or "").split())[:180].lower()
        cle = (str(h.get("who") or "").lower(), norme)
        if not norme or cle in vus:
            continue
        vus.add(cle)
        out.append(h)
    if not out and r.get("message"):
        out = [{"who": "Prospect", "when": "", "text": r.get("message")}]
    return out


def nom_fichier(client: dict, maintenant: datetime | None = None) -> str:
    import unicodedata
    n = unicodedata.normalize("NFD", str(client.get("name") or client.get("id") or "client"))
    n = re.sub(r"[^A-Za-z0-9]+", "-", "".join(c for c in n if unicodedata.category(c) != "Mn")).strip("-")
    d = (maintenant or datetime.now(timezone.utc)).strftime("%Y-%m-%d")
    return f"Mises-en-relation-{n or 'client'}-{d}.pdf"


def pdf_mises_en_relation(client: dict, records: list[dict],
                          maintenant: datetime | None = None) -> bytes:
    from fpdf import FPDF  # import tardif : seul ce rapport en a besoin

    nom = _propre(client.get("name") or client.get("id") or "")
    now = maintenant or datetime.now(timezone.utc)

    class _Doc(FPDF):
        def footer(self):
            self.set_y(-12)
            self.set_font("DejaVu", "", 7.5)
            self.set_text_color(*GRIS)
            self.cell(0, 5, f"Mises en relation — {nom} · page {self.page_no()}/{{nb}}", align="C")

    pdf = _Doc(format="A4", unit="mm")
    pdf.add_font("DejaVu", "", str(POLICES / "DejaVuSans.ttf"))
    pdf.add_font("DejaVu", "B", str(POLICES / "DejaVuSans-Bold.ttf"))
    pdf.set_margins(16, 16, 16)
    pdf.set_auto_page_break(True, margin=18)
    pdf.set_title(f"Mises en relation — {nom}")
    pdf.set_author("Webmarketing Conseil")
    pdf.alias_nb_pages()
    pdf.add_page()
    L = pdf.w - pdf.l_margin - pdf.r_margin

    def ecrire(txt, taille=10, gras=False, couleur=ENCRE, h=5.0, x=None, larg=None):
        pdf.set_font("DejaVu", "B" if gras else "", taille)
        pdf.set_text_color(*couleur)
        if x is not None:
            pdf.set_x(x)
        pdf.multi_cell(larg or (L - ((x or pdf.l_margin) - pdf.l_margin)), h, txt,
                       new_x="LMARGIN", new_y="NEXT")

    def place(mm: float):
        """Saute de page s'il reste moins de `mm` : évite un titre seul en bas."""
        if pdf.get_y() + mm > pdf.h - pdf.b_margin:
            pdf.add_page()

    # ── Synthèse ───────────────────────────────────────────────────────────
    mois: dict[str, list[dict]] = {}
    libelles: dict[str, str] = {}
    for r in records:
        k, lbl = _mois(r.get("at") or r.get("reply_at") or "")
        mois.setdefault(k, []).append(r)
        libelles[k] = lbl
    ordre = sorted(mois, reverse=True)
    total = len(records)

    ecrire(f"COMPTE RENDU — {nom.upper()}", 8.5, True, OR, 5)
    ecrire("Prospects transmis", 20, True, ENCRE, 10)
    ecrire(f"Édité le {_jour(now.isoformat())}", 8.5, False, GRIS, 5)
    pdf.ln(3)

    phrase = f"{total} prospect(s) transmis au total"
    if ordre:
        moyenne = round(total / len(ordre), 1)
        phrase += (f", de {libelles[ordre[-1]]} à {libelles[ordre[0]]}"
                   f" — soit {str(moyenne).replace('.', ',')} par mois en moyenne.")
    else:
        phrase += "."
    y0 = pdf.get_y()
    haut = 9 + 6.2 * len(ordre) + (4 if ordre else 0) + 6
    pdf.set_fill_color(*SABLE)
    pdf.set_draw_color(*TRAIT)
    pdf.rect(pdf.l_margin, y0, L, haut, style="DF", round_corners=True, corner_radius=2)
    pdf.set_y(y0 + 4)
    ecrire(phrase, 10.5, True, ENCRE, 5.5, x=pdf.l_margin + 5, larg=L - 10)
    if ordre:
        pdf.ln(2)
        for k in ordre:
            pdf.set_x(pdf.l_margin + 5)
            pdf.set_font("DejaVu", "", 9.5)
            pdf.set_text_color(*ENCRE)
            pdf.cell(60, 6.2, libelles[k])
            pdf.set_font("DejaVu", "B", 9.5)
            pdf.cell(20, 6.2, str(len(mois[k])), align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.set_y(max(pdf.get_y(), y0 + haut) + 6)

    if not records:
        ecrire("Aucune mise en relation enregistrée pour ce compte.", 10, False, GRIS)
        return bytes(pdf.output())

    # ── Détail mois par mois ───────────────────────────────────────────────
    for k in ordre:
        fiches = sorted(mois[k], key=lambda r: str(r.get("at") or ""), reverse=True)
        place(40)
        pdf.ln(2)
        pdf.set_font("DejaVu", "B", 13)
        pdf.set_text_color(*ENCRE)
        pdf.cell(pdf.get_string_width(libelles[k]) + 2, 7, libelles[k])
        pdf.set_font("DejaVu", "", 9)
        pdf.set_text_color(*GRIS)
        pdf.cell(0, 7, f"— {len(fiches)} mise(s) en relation", new_x="LMARGIN", new_y="NEXT")
        pdf.set_draw_color(*TRAIT)
        pdf.set_line_width(0.5)
        pdf.line(pdf.l_margin, pdf.get_y() + 0.5, pdf.l_margin + L, pdf.get_y() + 0.5)
        pdf.set_line_width(0.2)
        pdf.ln(4)

        for r in fiches:
            place(34)
            quand = _jour(r.get("at") or "")
            if quand:
                ecrire(f"Transmis le {quand}", 8, False, GRIS, 4.5)
            societe = _propre(r.get("company")) or "(société non renseignée)"
            ecrire(societe, 12, True, ENCRE, 6)
            if _propre(r.get("detail")):
                ecrire(_propre(r.get("detail")), 8.5, False, GRIS, 4.5)
            pdf.ln(1)
            for etiquette, valeur in (("CONTACT", r.get("contact")), ("CAMPAGNE", r.get("campaign"))):
                v = _propre(valeur)
                if not v:
                    continue
                y = pdf.get_y()
                pdf.set_font("DejaVu", "B", 7)
                pdf.set_text_color(*OR)
                pdf.cell(24, 5, etiquette)
                pdf.set_xy(pdf.l_margin + 24, y)
                ecrire(v, 9.5, False, ENCRE, 5, x=pdf.l_margin + 24)
            conv = _conversation(r)
            if conv:
                pdf.ln(1.5)
                ecrire("LA CONVERSATION", 7, True, OR, 4.5)
                pdf.ln(0.5)
            for hmsg in conv:
                qui = _propre(hmsg.get("who"))
                moi = qui.lower() == "vous"
                teinte = GRIS if moi else VERT
                place(14)
                page0, y_debut = pdf.page_no(), pdf.get_y()
                entete = qui.upper() + (f" · {_propre(hmsg.get('when'))}" if _propre(hmsg.get("when")) else "")
                ecrire(entete, 7, True, teinte, 4.5, x=pdf.l_margin + 4)
                ecrire(_propre(hmsg.get("text")), 9, False, (58, 53, 44), 4.6, x=pdf.l_margin + 4)
                # Filet de couleur à gauche du message (sur la page courante seulement
                # si le message a débordé : l'essentiel est de savoir qui parle).
                y_haut = y_debut if pdf.page_no() == page0 else pdf.t_margin
                pdf.set_draw_color(*teinte)
                pdf.set_line_width(0.8)
                pdf.line(pdf.l_margin + 1, y_haut + 0.5, pdf.l_margin + 1, pdf.get_y() - 0.5)
                pdf.set_line_width(0.2)
                pdf.ln(2.5)
            pdf.ln(2)
            pdf.set_draw_color(*TRAIT)
            pdf.line(pdf.l_margin, pdf.get_y(), pdf.l_margin + L, pdf.get_y())
            pdf.ln(5)

    return bytes(pdf.output())
