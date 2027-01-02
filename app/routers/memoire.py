"""Mémoire de règlement of a client (Etat des impayés, one client searched by code), as a PDF, and sent to the client:

- by email, the PDF attached (Brevo API or SMTP, the settings of the "Journal du jour");
- by WhatsApp: through the WhatsApp Business Cloud API when WHATSAPP_TOKEN and WHATSAPP_PHONE_NUMBER_ID are set (the PDF is
  sent as a document with the message); otherwise a wa.me link with the message is returned and the PDF is downloaded by
  the browser, to attach in WhatsApp.

The quittances are read again from the database with the criteria of the statement shown (the same as /etat), so the PDF
is what the screen shows. The client's addresses offered are only those stored on its file (TClient)."""
import base64
import logging
import re
import smtplib
import ssl
from datetime import date
from email.message import EmailMessage
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.auth import require_current_user
from app.config import settings
from app import whatsapp_robot
from app.agences import AGENCES, agence_of_client, agence_of_user, clients_restricted_to, email_sender
from app.database import get_db
from app.pdf_simple import PAGE_H, PAGE_W, Pdf, text_width as pdf_width
from app.routers.banques import ensure_proprietaire_columns
from app.routers.clients import ensure_contact_columns
from app.routers.impayes import unpaid_statement
from app.quittance_a_payer import for_memoire

router = APIRouter(prefix="/api/impayes-agence/memoire", tags=["Mémoire de règlement"], dependencies=[Depends(require_current_user)])
logger = logging.getLogger(__name__)

# The agency printed at the top of the reports (as src/data/agencyInfo.js of the frontend).
AGENCY = ["Cabinet d’Assurance Jemmali", "4, Rue Ohod - Mutuelleville", "1082 - Tunis", "Tél : 71 893 000", "Cell : 93 893 000"]
# Printed under « Total client » (as MEMOIRE_REMARQUE of EtatImpayeModal.js), with the RIB of the compagnie's account
# in « Gestion des banques » (company_rib).
MEMOIRE_REMARQUE = [
    "Nous vous informons que vous avez la possibilité de régler votre/vos prime(s) d’assurance par virement bancaire, "
    "en utilisant les coordonnées du compte ci-dessous :",
    "RIB",
    "Nous vous prions de bien vouloir nous transmettre une copie de l’ordre de virement afin de nous permettre d’identifier votre règlement.",
    "Nous vous remercions pour votre confiance et restons à votre entière disposition pour tout renseignement complémentaire.",
]
EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def _money(value: Any) -> str:
    return f"{float(value or 0):,.3f}".replace(",", " ").replace(".", ",")


def _date(value: Any) -> str:
    text_value = str(value or "")[:10]
    return "/".join(reversed(text_value.split("-"))) if text_value else ""


def _term(row: dict[str, Any]) -> str:
    tc, periode = (row.get("tc") or "").strip(), (row.get("periode") or "").strip()
    return f"T{periode}" if tc == "T" and periode else tc


def _rows(db: Session, code: str, piece: str, date_debut: date | None, date_fin: date | None, code_compagnie: int | None,
          tc: str | None = None, automobile: str | None = None) -> list[dict[str, Any]]:
    body = unpaid_statement(code_client=code, nom_client="", piece=piece, date_debut=date_debut, date_fin=date_fin, type_client="",
                            code_compagnie=code_compagnie, mise_en_demeure=False, limit=5000, tc=tc or "", debitee="", automobile=automobile or "",
                            user={}, db=db)  # the client's agency is checked by _client_of_user before
    # every compagnie of the client: the mémoire holds all its unpaid quittances (its total is the état's); a quittance
    # with a « Montant à payer » is asked for that amount
    return for_memoire(body["items"])


def rib_display(rib: str) -> str:
    """The RIB as printed on the mémoire: its digits by 4, separated by a space (0407 6161 0094 9921 4664), as in Gestion
    des banques;
    a N° holding letters (an old partial one, « ATB 20 1107 0090 33 ») is printed as kept."""
    value = (rib or "").strip()
    digits = re.sub(r"\D", "", value)
    if not digits or re.search(r"[^\d\s-]", value):
        return value
    return " ".join(digits[index:index + 4] for index in range(0, len(digits), 4))


def _rib_key(first: str) -> str:
    """The key of a Tunisian RIB (its last 2 digits), from its 18 first digits."""
    return str(97 - int(first) * 100 % 97).zfill(2)


def complete_rib(rib: str, label: str) -> str:
    """The whole RIB (20 digits) of an Attijari account of Gestion des banques, where they are kept without the code of
    the bank (04) and sometimes without the key: 076 161 00949921 46 -> 04076161009499214664, as completeRib of
    virement.js (the RIB of the agency's letters: 04076161009424923237 for 076 161 00942492 32). Another bank, or one
    that cannot be completed for sure: as kept."""
    digits = re.sub(r"\D", "", rib or "")
    if len(digits) == 20 and _rib_key(digits[:18]) == digits[18:]:
        return rib
    if "ATTIJ" not in (label or "").upper() or re.search(r"[^\d\s-]", rib or ""):
        return rib
    if len(digits) == 16 and digits.startswith("076161"):
        return f"04{digits}{_rib_key('04' + digits)}"
    whole = next((start + digits for start in ("04", "040", "04076")
                  if len(start + digits) == 20 and _rib_key((start + digits)[:18]) == (start + digits)[18:]), "")
    return whole or rib


def _wrap(value: str, width: float, size: float, bold: bool = False) -> list[str]:
    """The text on as many lines as it needs within the width, never cut: a word longer than the width is split."""
    lines: list[str] = []
    line = ""
    words: list[str] = []
    for word in value.split():
        while pdf_width(word, size, bold) > width and len(word) > 1:
            cut = len(word) - 1
            while cut > 1 and pdf_width(word[:cut], size, bold) > width:
                cut -= 1
            words.append(word[:cut])
            word = word[cut:]
        words.append(word)
    for word in words:
        candidate = f"{line} {word}".strip()
        if line and pdf_width(candidate, size, bold) > width:
            lines.append(line)
            line = word
        else:
            line = candidate
    return lines + ([line] if line else [])


def _client_of_user(db: Session, code: str, user: dict[str, Any]) -> dict[str, Any]:
    """The client, when the user may see it: a user of one agency only the clients of that agency (rattachés to it,
    else by their ville)."""
    ensure_contact_columns(db)  # agence_rattachement
    client = _client(db, code)
    agence = clients_restricted_to(db, user)
    if agence and agence_of_client(client) != agence:
        raise HTTPException(status_code=403, detail=f"Le client {code} n’est pas un client de l’agence {AGENCES[agence]['nom']}.")
    return client


def _client(db: Session, code: str) -> dict[str, Any]:
    row = db.execute(text(f'SELECT * FROM "{settings.db_schema}"."TClient" WHERE TRIM(code_client) = :c LIMIT 1'), {"c": code}).mappings().first()
    if row is None:
        raise HTTPException(status_code=404, detail=f"Client {code} introuvable.")
    client = dict(row)
    # the address of the mémoire, as FIRST_ADDRESS of impayes.py: the Bureau one when it is the « Adresse de
    # correspondance » (Correspondant 'B') and filled, or when the Domicile one is only a placeholder (".", "0", "S")
    real = re.compile(r"[^\W\d_].*[^\W\d_]")
    bureau = bool(real.search(str(client.get("adresse_b") or "").strip()))
    domicile = bool(real.search(str(client.get("adresse") or "").strip()))
    if bureau and (str(client.get("Correspondant") or "").strip().upper() == "B" or not domicile):
        client.update(adresse=client.get("adresse_b"), ville=client.get("ville_b"), cp=client.get("cp_b"))
    return client


def _values(client: dict[str, Any], json_keys: tuple[str, ...], columns: tuple[str, ...]) -> list[str]:
    out: list[str] = []
    for key in json_keys:
        for item in client.get(key) or []:
            if isinstance(item, dict):
                out.append(str(item.get("value") or "").strip())
    out += [str(client.get(column) or "").strip() for column in columns]
    return out


def contacts_of(client: dict[str, Any]) -> dict[str, list[str]]:
    """The emails and phone numbers stored on the client file (its contacts, then the legacy columns); placeholders
    ("neant", ".") and invalid values are left out, nothing is made up."""
    emails, phones = [], []
    for value in _values(client, ("emails_domicile", "emails_bureau"), ("adresse_email", "email1", "email2", "email3", "emailb2", "emailb3")):
        if EMAIL_RE.match(value) and value.lower() not in (e.lower() for e in emails):
            emails.append(value)
    for value in _values(client, ("telephones_domicile", "telephones_bureau"), ("mobile", "tel", "tel1", "tel2", "tel3", "tel_b", "tel_b2", "tel_b3", "tel_b4")):
        digits = re.sub(r"\D", "", value)
        if len(digits) >= 8 and digits not in (re.sub(r"\D", "", p) for p in phones):
            phones.append(value)
    # The canal of the client's file (Type d'envoi). A client without one: a société by email, a particulier by
    # WhatsApp; when the file has no contact for that canal, the other one if it has (else that canal, typed by hand).
    chosen = str(client.get("type_envoi") or "").strip().lower()
    societe = str(client.get("Type_Client") or client.get("type_client") or "").strip().upper() == "S"
    if chosen in ("email", "whatsapp"):
        canal = chosen
    elif societe:
        canal = "email" if emails or not phones else "whatsapp"
    else:
        canal = "whatsapp" if phones or not emails else "email"
    return {"emails": emails, "telephones": phones, "type_envoi": chosen or None, "canal": canal,
            "type_client": "S" if societe else "P", "langue": langue_of(client)}


def langue_of(client: dict[str, Any]) -> str:
    """The language of the messages sent to the client: 'it' for a client of Italian nationality (Nationnalite
    ITALIENNE, and the spellings found in the file: ITALIE, ITALINNE), else 'fr'."""
    nationalite = str(client.get("Nationnalite") or client.get("nationnalite") or "").strip().upper()
    return "it" if nationalite.startswith("ITAL") else "fr"


def bank_name(rib: str, label: str) -> str:
    """« Attijari Bank » only for an account held there (its name in Gestion des banques, or a RIB starting with 04, the
    code of Attijari), as bankName of EtatImpayeModal.js: the compte ASTREE is at the ATB, the line is then left out."""
    digits = re.sub(r"\D", "", rib or "")
    return "Attijari Bank" if "ATTIJ" in (label or "").upper() or (len(digits) == 20 and digits.startswith("04")) else ""


# Printed when « Bénéficiaire » is empty in Gestion des banques.
DEFAULT_BENEFICIAIRE = "Assurance Jemmali"


def company_rib(db: Session, rows: list[dict[str, Any]]) -> dict[str, str]:
    """The account printed on the mémoire: the N° compte bancaire (rib), the « Bénéficiaire » and the « Banque de
    l'agence » of the active technique account (Type_Dep 'T') of the mémoire's compagnie in « Gestion des banques »
    (TBanque), as accountOf of EtatImpayeModal.js. Empty ones: Assurance Jemmali, and Attijari Bank for an account held
    there (else no banque). An empty rib when there is no account (the virement note is then left out)."""
    company = next((row.get("code_compagnie") for row in rows if row.get("code_compagnie") is not None), None)
    if company is None:
        return {"rib": "", "beneficiaire": "", "banque": ""}
    ensure_proprietaire_columns(db)
    row = db.execute(text(
        f'SELECT TRIM(num_compte_b) AS rib, TRIM(prenom_proprietaire) AS beneficiaire, TRIM(nom_proprietaire) AS banque, '
        f'CONCAT_WS(\' \', code_banque, nom_banque) AS label '
        f'FROM "{settings.db_schema}"."TBanque" '
        'WHERE "Code_Compagnie" = :c AND COALESCE("Archive", FALSE) = FALSE AND COALESCE(NULLIF(TRIM("Type_Dep"), \'\'), \'T\') = \'T\' '
        "AND COALESCE(TRIM(num_compte_b), '') <> '' ORDER BY code_banque LIMIT 1"), {"c": company}).mappings().first()
    row = row or {}
    rib = complete_rib(row.get("rib") or "", row.get("label") or "")
    if not rib:
        return {"rib": "", "beneficiaire": "", "banque": ""}
    return {"rib": rib, "beneficiaire": row.get("beneficiaire") or DEFAULT_BENEFICIAIRE, "banque": row.get("banque") or bank_name(rib, row.get("label") or "")}


def company_ribs(db: Session, rows: list[dict[str, Any]]) -> list[tuple[str, dict[str, str]]]:
    """The one account printed on the mémoire: that of the compagnie with the highest Total compagnie (sum of its soldes;
    a tie: the first in the order of its tables), as [(compagnie, account)]. That compagnie without an account in Gestion
    des banques: the next highest one with an account (no RIB made up); none: []."""
    companies: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        companies.setdefault(row.get("nom_compagnie") or "Sans compagnie", []).append(row)
    ranked = sorted(companies.items(), key=lambda item: -round(sum(float(r.get("solde") or 0) for r in item[1]), 3))
    for name, items in ranked:  # sorted is stable: a tie keeps the order of the tables
        account = company_rib(db, items)
        if account.get("rib"):
            return [(name, account)]
    return []


def memoire_pdf(client: dict[str, Any], rows: list[dict[str, Any]],
                account: dict[str, str] | list[tuple[str, dict[str, str]]] | None = None) -> bytes:
    """The Mémoire de règlement as on screen: the agency, the client, its unpaid quittances by compagnie, the totals, and
    the account of each compagnie (company_ribs; one account alone: a dict)."""
    accounts = [("", account)] if isinstance(account, dict) else list(account or [])
    accounts = [(name, item) for name, item in accounts if (item or {}).get("rib")]
    pdf = Pdf()
    left, right = 40, PAGE_W - 40
    # columns: N° Police, TC, Échéance, Prime, Solde, Risque, Observation (key, x, width, alignment); a compagnie with
    # automobile policies (Nature Tarif « A ») has an Immatriculation column too, between Risque and Observation
    plain = [("N° Police", 40, 78, "left"), ("TC", 118, 44, "left"), ("Échéance", 162, 54, "left"), ("Prime", 216, 62, "right"),
             ("Solde", 278, 62, "right"), ("Risque", 340, 120, "left"), ("Observation", 460, 95, "left")]
    auto = [("N° Police", 40, 72, "left"), ("TC", 112, 44, "left"), ("Échéance", 156, 52, "left"), ("Prime", 208, 56, "right"),
            ("Solde", 264, 56, "right"), ("Risque", 320, 96, "left"), ("Immatriculation", 416, 66, "left"), ("Observation", 482, 73, "left")]
    cols = plain

    def header() -> float:
        for index, line in enumerate(AGENCY):
            pdf.text(left, 50 + index * 12, line, 9, color=(0.12, 0.29, 0.53))
        today = date.today().strftime("%d/%m/%Y")
        pdf.text(right, 50, today, 9, bold=True, align="right")
        pdf.text(right - pdf_width(today, 9, True) - 3, 50, "Date :", 9, align="right")
        pdf.box(PAGE_W / 2 - 115, 118, 230, 30, stroke=0.2)
        pdf.box(PAGE_W / 2 - 112, 121, 224, 24, stroke=0.2)
        pdf.text(PAGE_W / 2, 137, "MÉMOIRE DE RÈGLEMENT", 13, bold=True, align="center")
        return 170

    def table_head(y: float) -> float:
        pdf.box(left, y, right - left, 16, fill=(0.94, 0.96, 0.97), stroke=0.75)
        for label, x, width, align in cols:
            pdf.text(x + width - 4 if align == "right" else x + 4, y + 11, label, 8, bold=True, align=align)
        return y + 16

    y = header()
    name = str(client.get("nom_client") or "").strip()
    for label, value in (("Client :", f"{str(client.get('code_client') or '').strip()}  {name}"), ("Adresse :", client.get("adresse")),
                         ("Ville :", client.get("ville")), ("Code postal :", client.get("cp"))):
        pdf.text(left + 12, y, label, 9, bold=True)
        for line in _wrap(str(value if value is not None else "—").strip() or "—", right - left - 110, 9) or ["—"]:
            pdf.text(left + 110, y, line, 9)
            y += 12
        y += 2
    y += 8
    companies: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        companies.setdefault(row.get("nom_compagnie") or "Sans compagnie", []).append(row)
    for company, items in companies.items():
        if y > PAGE_H - 120:
            pdf.new_page()
            y = 50
        pdf.text(left + 12, y + 4, f"Compagnie : {company}", 10, bold=True)
        cols = auto if any(row.get("nature_auto") for row in items) else plain
        y = table_head(y + 12)
        for row in items:
            values = [row.get("num_int") or "", _term(row), _date(row.get("echeance")), _money(row.get("montant_quittance")),
                      _money(row.get("solde")), row.get("risque") or "", row.get("observation") or ""]
            if cols is auto:
                values.insert(6, row.get("immatriculation") or ("—" if row.get("nature_auto") else ""))
            # every value whole: a long risque / observation goes on more lines and the row grows
            cells = [_wrap(str(value), width - 8, 8) for (label, x, width, align), value in zip(cols, values)]
            height = 6 + 10 * max(1, *(len(lines) for lines in cells))
            if y + height > PAGE_H - 40:
                pdf.new_page()
                y = table_head(50)
            for (label, x, width, align), lines in zip(cols, cells):
                for index, line in enumerate(lines):
                    pdf.text(x + width - 4 if align == "right" else x + 4, y + 11 + index * 10, line, 8, align=align)
            pdf.line(left, y + height, right, y + height, gray=0.85)
            y += height
        pdf.box(left, y, right - left, 16, fill=(0.97, 0.98, 0.98), stroke=0.75)
        pdf.text(left + 4, y + 11, "Total compagnie", 8, bold=True)
        solde_col = next(col for col in cols if col[0] == "Solde")
        pdf.text(solde_col[1] + solde_col[2] - 4, y + 11, _money(sum(float(r.get("solde") or 0) for r in items)), 8, bold=True, align="right")
        y += 30
    if y > PAGE_H - 50:
        pdf.new_page()
        y = 50
    pdf.text(right, y, f"Total client  {_money(sum(float(r.get('solde') or 0) for r in rows))} TND", 11, bold=True, align="right")
    if not accounts:  # no account of the compagnies in Gestion des banques: no virement note (no RIB made up)
        return pdf.output()
    y += 18
    # The virement note, small under the totals: framed, all in bold: the first sentence, then one row of boxes
    # (Bénéficiaire, Banque, RIB) per compagnie (its name first when there are several), the request for the ordre de
    # virement, then the thanks.
    size, step = 7.5, 10
    lead = _wrap(MEMOIRE_REMARQUE[0], right - left - 20, size, True)
    request = _wrap(MEMOIRE_REMARQUE[2], right - left - 20, size, True)
    thanks = _wrap(MEMOIRE_REMARQUE[3], right - left - 20, size, True)
    gap, inner = 8, right - left - 20
    boxes = []  # per compagnie: its cells, their widths, their lines, the height of its row
    for name, item in accounts:
        cells = [(label, value) for label, value in (("COMPAGNIE", name if len(accounts) > 1 else ""), ("BÉNÉFICIAIRE", item.get("beneficiaire") or ""),
                                                     ("BANQUE", item.get("banque") or ""), ("RIB", rib_display(item["rib"]))) if value]
        # each box: its label small above, its value in bold, whole (on more lines when long); the boxes share the width,
        # the RIB's box the widest, the compagnie's the narrowest, and take the height of the longest value
        weights = [1.35 if label == "RIB" else 0.8 if label == "COMPAGNIE" else 1 for label, _ in cells]
        widths = [(inner - gap * (len(cells) - 1)) * weight / sum(weights) for weight in weights]
        texts = [_wrap(value, cell - 12, 9, True) for (label, value), cell in zip(cells, widths)]
        boxes.append((cells, widths, texts, 15 + 11 * max(len(lines) for lines in texts)))
    rows_height = sum(box for *_, box in boxes) + 6 * (len(boxes) - 1)
    height = 12 + step * len(lead) + rows_height + 11 + step * len(request) + 2 + step * len(thanks) + 2
    if y + height > PAGE_H - 30:
        pdf.new_page()
        y = 50
    pdf.box(left, y, right - left, height, fill=(0.975, 0.985, 0.985), stroke=0.8)
    pdf.box(left, y, 2.5, height, fill=(0.11, 0.48, 0.44), stroke=None)
    y += 12
    for line in lead:
        pdf.text(left + 10, y, line, size, bold=True)
        y += step
    for number, (cells, widths, texts, box) in enumerate(boxes):
        x = left + 10
        for (label, _), cell, lines in zip(cells, widths, texts):
            pdf.box(x, y - 3, cell, box, fill=(1, 1, 1), stroke=0.5)
            pdf.text(x + 6, y + 5, label, 6, bold=True, color=(0.36, 0.42, 0.45))
            for index, line in enumerate(lines):
                pdf.text(x + 6, y + 17 + index * 11, line, 9, bold=True)
            x += cell + gap
        y += box + (6 if number < len(boxes) - 1 else 0)
    y += 11
    for line in request:
        pdf.text(left + 10, y, line, size, bold=True)
        y += step
    y += 2
    for line in thanks:
        pdf.text(left + 10, y, line, size, bold=True)
        y += step
    return pdf.output()


# The documents sent to the clients (app table, created when the first one is sent): the Etat des impayés shows when each
# client last received its mémoire, the mémoire and the Gestion des sinistres the last one sent to the client searched.
# objet: memoire, sinistre, quittance, polices or flotte (the rows sent before this column existed are mémoires).
ENVOIS_DDL = """
CREATE TABLE IF NOT EXISTS dbo."TMemoireEnvoi" (
    id serial PRIMARY KEY, code_client varchar(8) NOT NULL, canal varchar(10) NOT NULL, destinataire varchar(200),
    utilisateur varchar(60), date_envoi timestamptz NOT NULL DEFAULT now()
)
"""
ENVOIS_OBJET_DDL = """ALTER TABLE dbo."TMemoireEnvoi" ADD COLUMN IF NOT EXISTS objet varchar(12) NOT NULL DEFAULT 'memoire',
    ADD COLUMN IF NOT EXISTS reference varchar(30)"""  # reference: the document sent (the N° of the sinistre)
OBJETS = ("memoire", "sinistre", "quittance", "polices", "flotte")


def _envois_ready(db: Session) -> bool:
    """True when the table exists (its objet column then added if missing); False when nothing was ever sent."""
    if not db.execute(text("SELECT to_regclass('dbo.\"TMemoireEnvoi\"')")).scalar():
        return False
    db.execute(text(ENVOIS_OBJET_DDL))
    db.commit()
    return True


def _record_send(db: Session, code: str, canal: str, to: str, user: dict[str, Any], objet: str = "memoire", reference: str = "") -> str | None:
    """Notes the document sent; returns its date. A failure here never undoes the sending."""
    try:
        db.execute(text(ENVOIS_DDL))
        db.execute(text(ENVOIS_OBJET_DDL))
        sent = db.execute(
            text('INSERT INTO dbo."TMemoireEnvoi" (code_client, canal, destinataire, utilisateur, objet, reference) VALUES (:c, :k, :d, :u, :o, :r) RETURNING date_envoi'),
            {"c": code[:8], "k": canal, "d": to[:200], "u": str(user.get("sub") or "")[:60], "o": objet, "r": reference.strip()[:30] or None},
        ).scalar()
        db.commit()
        return sent.isoformat() if sent else None
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        logger.warning("mémoire %s: sending not recorded: %s", code, exc)
        return None


@router.get("/envois")
def last_sendings(canal: str = Query(pattern="^(email|whatsapp)$"), db: Session = Depends(get_db)) -> dict[str, Any]:
    """The date each client was last sent its mémoire by this canal: { code_client: date }."""
    try:
        if not _envois_ready(db):
            return {"envois": {}}
        rows = db.execute(
            text('SELECT TRIM(code_client) AS code, MAX(date_envoi) AS dernier FROM dbo."TMemoireEnvoi" WHERE canal = :k AND objet = \'memoire\' GROUP BY TRIM(code_client)'),
            {"k": canal},
        ).all()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        raise HTTPException(status_code=503, detail=f"Base de données indisponible : {str(getattr(exc, 'orig', exc))[:200]}") from exc
    return {"envois": {row[0]: row[1].isoformat() for row in rows}}


def _file_name(code: str) -> str:
    return f"memoire_reglement_{code}_{date.today():%Y%m%d}.pdf"


@router.get("/{code_client}/dernier-envoi")
def last_sending(code_client: str, objet: str = Query(default="memoire", pattern="^(memoire|sinistre|quittance|polices|flotte)$"),
                 reference: str = Query(default="", max_length=30),
                 user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    """The last document of this kind sent to the client (any canal): { dernier: { date, canal, destinataire } | null };
    with a reference, the last sending of that document (a sinistre by its N°)."""
    code = code_client.strip()
    _client_of_user(db, code, user)
    try:
        if not _envois_ready(db):
            return {"objet": objet, "dernier": None}
        row = db.execute(
            text('SELECT date_envoi, canal, destinataire FROM dbo."TMemoireEnvoi" WHERE TRIM(code_client) = :c AND objet = :o '
                 'AND (:r = \'\' OR TRIM(reference) = :r) ORDER BY date_envoi DESC LIMIT 1'),
            {"c": code, "o": objet, "r": reference.strip()},
        ).first()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        raise HTTPException(status_code=503, detail=f"Base de données indisponible : {str(getattr(exc, 'orig', exc))[:200]}") from exc
    return {"objet": objet, "dernier": {"date": row[0].isoformat(), "canal": row[1], "destinataire": row[2]} if row else None}


@router.get("/{code_client}/contacts")
def client_contacts(code_client: str, user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    client = _client_of_user(db, code_client.strip(), user)
    return {"code_client": str(client.get("code_client") or "").strip(), "nom_client": str(client.get("nom_client") or "").strip(), **contacts_of(client)}


@router.get("/{code_client}/pdf")
def memoire_download(
    code_client: str,
    piece: str = Query(default="avec", pattern="^(avec|sans)$"),
    date_debut: date | None = None,
    date_fin: date | None = None,
    code_compagnie: int | None = None,
    tc: str = Query(default="", pattern="^(|C|T)$"),
    automobile: str = Query(default="", pattern="^(|O|N)$"),
    user: dict[str, Any] = Depends(require_current_user),
    db: Session = Depends(get_db),
) -> Response:
    code = code_client.strip()
    client = _client_of_user(db, code, user)
    rows = _rows(db, code, piece, date_debut, date_fin, code_compagnie, tc, automobile)
    return Response(memoire_pdf(client, rows, company_ribs(db, rows)), media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{_file_name(code)}"'})


class Envoi(BaseModel):
    canal: str = Field(pattern="^(email|whatsapp)$")
    destinataire: str = Field(min_length=3, max_length=120)
    sujet: str = Field(default="", max_length=200)
    message: str = Field(default="", max_length=4000)
    piece: str = Field(default="avec", pattern="^(avec|sans)$")
    date_debut: date | None = None
    date_fin: date | None = None
    code_compagnie: int | None = None
    tc: str | None = Field(default=None, pattern="^(|C|T)$")  # comptant / terme / both
    automobile: str | None = Field(default=None, pattern="^(|O|N)$")  # automobile / non automobile / both

    # The criteria of the statement come as they are on screen: an empty one ("") is no criterion.
    @field_validator("date_debut", "date_fin", "code_compagnie", mode="before")
    @classmethod
    def _empty_is_none(cls, value: Any) -> Any:
        return None if isinstance(value, str) and not value.strip() else value


def _send_email(to: str, subject: str, body: str, pdf: bytes, name: str, agence: str) -> None:
    """The message with the PDF attached (raises on failure), from the agency's address: the Brevo API when its key is
    set, else SMTP."""
    sender = email_sender(agence) or to
    if settings.brevo_api_key:
        if not email_sender(agence):
            raise RuntimeError("Indiquez sur le serveur l’adresse d’envoi (SMTP_FROM), validée comme expéditeur dans Brevo.")
        answer = httpx.post("https://api.brevo.com/v3/smtp/email", timeout=30, headers={"api-key": settings.brevo_api_key, "accept": "application/json"},
                            json={"sender": {"name": AGENCY[0], "email": sender}, "to": [{"email": to}], "subject": subject, "textContent": body,
                                  "attachment": [{"content": base64.b64encode(pdf).decode(), "name": name}]})
        if answer.status_code >= 300:
            raise RuntimeError(f"Brevo {answer.status_code} : {answer.text[:200]}")
        return
    if not (settings.smtp_host and settings.smtp_user and settings.smtp_password):
        raise RuntimeError("L’envoi d’email n’est pas configuré sur le serveur (BREVO_API_KEY ou SMTP_HOST / SMTP_USER / SMTP_PASSWORD).")
    message = EmailMessage()
    message["Subject"], message["From"], message["To"] = subject, f"{AGENCY[0]} <{sender}>", to
    message.set_content(body)
    message.add_attachment(pdf, maintype="application", subtype="pdf", filename=name)
    context = ssl.create_default_context()
    if settings.smtp_port == 465:
        with smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=30, context=context) as server:
            server.login(settings.smtp_user, settings.smtp_password)
            server.send_message(message)
    else:
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=30) as server:
            server.starttls(context=context)
            server.login(settings.smtp_user, settings.smtp_password)
            server.send_message(message)


def whatsapp_number(value: str) -> str:
    """Digits only, in international form (8 digits: a Tunisian number, 216 added)."""
    digits = re.sub(r"\D", "", value)
    if digits.startswith("00"):
        digits = digits[2:]
    return "216" + digits if len(digits) == 8 else digits


def _send_whatsapp(number: str, message: str, pdf: bytes, name: str) -> None:
    """The PDF as a document, the message as its caption, through the WhatsApp Business Cloud API (raises on failure)."""
    base = f"https://graph.facebook.com/v21.0/{settings.whatsapp_phone_number_id}"
    auth = {"Authorization": f"Bearer {settings.whatsapp_token}"}
    upload = httpx.post(f"{base}/media", headers=auth, timeout=30, data={"messaging_product": "whatsapp", "type": "application/pdf"},
                        files={"file": (name, pdf, "application/pdf")})
    if upload.status_code >= 300:
        raise RuntimeError(upload.text[:300])
    media = upload.json()["id"]
    if settings.whatsapp_memoire_template:
        # A template parameter may not hold line breaks: the message is written on one line.
        flat = re.sub(r"\s*\n+\s*", " ", message).strip()[:1000] or " "
        body = {"messaging_product": "whatsapp", "to": number, "type": "template", "template": {
            "name": settings.whatsapp_memoire_template, "language": {"code": settings.whatsapp_template_language},
            "components": [
                {"type": "header", "parameters": [{"type": "document", "document": {"id": media, "filename": name}}]},
                {"type": "body", "parameters": [{"type": "text", "text": flat}]},
            ]}}
    else:
        # the message first, then the PDF under it (a caption would put the PDF above the text)
        if message.strip():
            text_answer = httpx.post(f"{base}/messages", headers=auth, timeout=30,
                                     json={"messaging_product": "whatsapp", "to": number, "type": "text", "text": {"body": message[:4096]}})
            if text_answer.status_code >= 300:
                raise RuntimeError(text_answer.text[:300])
        body = {"messaging_product": "whatsapp", "to": number, "type": "document", "document": {"id": media, "filename": name}}
    answer = httpx.post(f"{base}/messages", headers=auth, timeout=30, json=body)
    if answer.status_code >= 300:
        try:
            reason = answer.json().get("error", {}).get("message") or answer.text
        except ValueError:
            reason = answer.text
        raise RuntimeError(reason[:300])


@router.post("/{code_client}/envoyer")
def send_memoire(code_client: str, payload: Envoi, user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    """Sent from the WhatsApp number or the email address of the user's agency: the one whose clients only it sees
    (May M.: Hammamet, Maaoui E.: Tunis), else its lieu (Tunis, Hammamet)."""
    code = code_client.strip()
    agence = clients_restricted_to(db, user) or agence_of_user(db, user)
    client = _client_of_user(db, code, user)
    rows = _rows(db, code, payload.piece, payload.date_debut, payload.date_fin, payload.code_compagnie, payload.tc, payload.automobile)
    if not rows:
        raise HTTPException(status_code=422, detail="Aucune quittance impayée : il n’y a pas de mémoire de règlement à envoyer.")
    pdf, name = memoire_pdf(client, rows, company_ribs(db, rows)), _file_name(code)
    to = payload.destinataire.strip()
    if payload.canal == "email":
        if not EMAIL_RE.match(to):
            raise HTTPException(status_code=422, detail="Adresse email invalide.")
        try:
            _send_email(to, payload.sujet.strip() or f"Mémoire de règlement – {AGENCY[0]}", payload.message, pdf, name, agence)
        except Exception as exc:  # noqa: BLE001 - the reason is shown to the user
            logger.warning("mémoire %s: email to %s failed: %s", code, to, exc)
            raise HTTPException(status_code=502, detail=f"L’email n’a pas pu être envoyé : {exc}") from exc
        return {"canal": "email", "destinataire": to, "envoye": True, "fichier": name, "agence": AGENCES[agence]["nom"],
                "date_envoi": _record_send(db, code, "email", to, user)}
    number = whatsapp_number(to)
    if len(number) < 10:
        raise HTTPException(status_code=422, detail="Numéro WhatsApp invalide.")
    # The WhatsApp robot of the user's agency (its number linked in Administration → WhatsApp) sends it directly, free of
    # charge; never the robot of another agency.
    robot_problem = None
    robot = whatsapp_robot.robot(agence)
    if robot.configured():
        try:
            robot.send_document(number, pdf, name, payload.message)
            return {"canal": "whatsapp", "destinataire": number, "envoye": True, "fichier": name, "agence": AGENCES[agence]["nom"],
                    "date_envoi": _record_send(db, code, "whatsapp", number, user)}
        except Exception as exc:  # noqa: BLE001 - the share fallback below is offered, with the reason
            logger.warning("mémoire %s: WhatsApp robot to %s failed: %s", code, number, exc)
            robot_problem = f"Envoi direct impossible : {exc}"
    if not robot_problem and settings.whatsapp_token and settings.whatsapp_phone_number_id:
        try:
            _send_whatsapp(number, payload.message, pdf, name)
        except Exception as exc:  # noqa: BLE001
            logger.warning("mémoire %s: WhatsApp to %s failed: %s", code, number, exc)
            raise HTTPException(status_code=502, detail=f"Le message WhatsApp n’a pas pu être envoyé : {exc}") from exc
        return {"canal": "whatsapp", "destinataire": number, "envoye": True, "fichier": name, "date_envoi": _record_send(db, code, "whatsapp", number, user)}
    # No WhatsApp API on the server: WhatsApp opens with the message written; the PDF (downloaded) is attached there.
    return {"canal": "whatsapp", "destinataire": number, "envoye": False, "fichier": name, "avertissement": robot_problem,
            "lien": f"https://wa.me/{number}?text={quote(payload.message)}"}


class QuittanceEnvoi(BaseModel):
    """A quittance printed in the browser (its PDF, base64), sent to the client with the message typed."""
    canal: str = Field(pattern="^(email|whatsapp)$")
    destinataire: str = Field(min_length=3, max_length=120)
    sujet: str = Field(default="", max_length=200)
    message: str = Field(default="", max_length=4000)
    fichier: str = Field(min_length=5, max_length=120, pattern=r"^[\w .\-]+\.pdf$")
    pdf: str = Field(min_length=20, max_length=8_000_000)
    objet: str = Field(default="quittance", pattern="^(quittance|sinistre|polices|flotte)$")  # what is sent, kept with its date
    reference: str = Field(default="", max_length=30)  # the N° of the sinistre sent


@router.post("/{code_client}/quittance/envoyer")
def send_quittance(code_client: str, payload: QuittanceEnvoi, user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    """« Envoyer » of the quittance printed: by email (with the PDF attached) or WhatsApp (the robot of the user's agency,
    else the WhatsApp API, else a wa.me link with the message, the PDF downloaded to attach by hand), as the mémoire."""
    code = code_client.strip()
    agence = clients_restricted_to(db, user) or agence_of_user(db, user)
    _client_of_user(db, code, user)
    try:
        pdf = base64.b64decode(payload.pdf, validate=True)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Fichier PDF illisible.") from exc
    if not pdf.startswith(b"%PDF"):
        raise HTTPException(status_code=422, detail="Le fichier envoyé n’est pas un PDF.")
    name, to = payload.fichier.strip(), payload.destinataire.strip()
    if payload.canal == "email":
        if not EMAIL_RE.match(to):
            raise HTTPException(status_code=422, detail="Adresse email invalide.")
        try:
            _send_email(to, payload.sujet.strip() or f"Quittance de règlement – {AGENCY[0]}", payload.message, pdf, name, agence)
        except Exception as exc:  # noqa: BLE001 - the reason is shown to the user
            logger.warning("quittance %s: email to %s failed: %s", name, to, exc)
            raise HTTPException(status_code=502, detail=f"L’email n’a pas pu être envoyé : {exc}") from exc
        return {"canal": "email", "destinataire": to, "envoye": True, "fichier": name, "date_envoi": _record_send(db, code, "email", to, user, payload.objet, payload.reference)}
    number = whatsapp_number(to)
    if len(number) < 10:
        raise HTTPException(status_code=422, detail="Numéro WhatsApp invalide.")
    robot_problem = None
    robot = whatsapp_robot.robot(agence)
    if robot.configured():
        try:
            robot.send_document(number, pdf, name, payload.message)
            return {"canal": "whatsapp", "destinataire": number, "envoye": True, "fichier": name, "date_envoi": _record_send(db, code, "whatsapp", number, user, payload.objet, payload.reference)}
        except Exception as exc:  # noqa: BLE001 - the share fallback below is offered, with the reason
            logger.warning("quittance %s: WhatsApp robot to %s failed: %s", name, number, exc)
            robot_problem = f"Envoi direct impossible : {exc}"
    if not robot_problem and settings.whatsapp_token and settings.whatsapp_phone_number_id:
        try:
            _send_whatsapp(number, payload.message, pdf, name)
        except Exception as exc:  # noqa: BLE001
            logger.warning("quittance %s: WhatsApp to %s failed: %s", name, number, exc)
            raise HTTPException(status_code=502, detail=f"Le message WhatsApp n’a pas pu être envoyé : {exc}") from exc
        return {"canal": "whatsapp", "destinataire": number, "envoye": True, "fichier": name, "date_envoi": _record_send(db, code, "whatsapp", number, user, payload.objet, payload.reference)}
    return {"canal": "whatsapp", "destinataire": number, "envoye": False, "fichier": name, "avertissement": robot_problem,
            "lien": f"https://wa.me/{number}?text={quote(payload.message)}"}
