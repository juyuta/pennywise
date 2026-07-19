"""Core parsing, transformation, and chart/export logic for Pennywise."""
# pyright: reportMissingImports=false
# pyright: reportMissingModuleSource=false
from __future__ import annotations

import io
import logging
import re
import zipfile
from pathlib import Path
from dataclasses import dataclass
from typing import Any, Iterable
from collections.abc import Sequence

import pandas as pd
import pdfplumber
import plotly.express as px
import plotly.graph_objects as go

try:
    import fitz  # PyMuPDF
except Exception:  # pragma: no cover - optional dependency
    fitz = None

try:
    import pytesseract
except Exception:  # pragma: no cover - optional dependency
    pytesseract = None

from PIL import Image

logger = logging.getLogger('../log/the.log')

DB_DIR = Path(__file__).resolve().parents[1] / "data"
DB_FILE = DB_DIR / "transactions.csv"
RULES_FILE = DB_DIR / "rules.txt"
STORE_COLUMNS = ["date", "description", "amount", "account"]

DATE_ALIASES = {"date", "transaction date", "posted date", "booking date"}
DESC_ALIASES = {"description", "details", "merchant", "narrative", "memo"}
AMOUNT_ALIASES = {"amount", "transaction amount", "value"}
DEBIT_ALIASES = {"debit", "withdrawal", "outflow", "money out"}
CREDIT_ALIASES = {"credit", "deposit", "inflow", "money in"}
ACCOUNT_ALIASES = {
    "account",
    "account name",
    "wallet",
    "account number",
    "acct number",
    "card number",
    "card no",
    "card no.",
}
TYPE_ALIASES = {"type", "transaction type", "dr/cr", "direction"}
BALANCE_ALIASES = {"balance", "running balance", "available balance"}

CATEGORY_RULES = {
    "Groceries": ["grocery", "supermarket", "aldi", "tesco", "walmart", "costco", "whole foods"],
    "Dining": ["restaurant", "cafe", "coffee", "uber eats", "doordash", "grabfood"],
    "Transport": ["uber", "lyft", "taxi", "transit", "train", "fuel", "petrol", "shell"],
    "Housing": ["rent", "mortgage", "property", "apartment", "maintenance"],
    "Utilities": ["electric", "water", "internet", "broadband", "phone", "utility"],
    "Insurance": ["insurance", "premium"],
    "Healthcare": ["clinic", "hospital", "pharmacy", "medical", "dental"],
    "Shopping": ["amazon", "shopee", "lazada", "mall", "store"],
    "Entertainment": ["netflix", "spotify", "cinema", "steam", "game"],
    "Travel": ["air", "hotel", "booking", "agoda", "expedia"],
    "Salary": ["salary", "payroll", "wages"],
    "Transfer": ["transfer", "fast", "giro", "ach", "zelle", "venmo", "cash app"],
    "Investment": ["broker", "investment", "robinhood", "fidelity", "vanguard"],
}

@dataclass
class ParseResult:
    account: str
    df: pd.DataFrame
    parser: str


def tesseract_is_available() -> bool:
    if pytesseract is None:
        return False
    try:
        pytesseract.get_tesseract_version()
    except Exception:
        return False
    return True


OCR_AVAILABLE = fitz is not None and pytesseract is not None and tesseract_is_available()


def parse_custom_rules(raw_text: str) -> dict[str, list[str]]:
    rules: dict[str, list[str]] = {}
    for line in raw_text.splitlines():
        cleaned = line.strip()
        if not cleaned or cleaned.startswith("#"):
            continue
        if ":" not in cleaned:
            continue
        category, keywords_blob = cleaned.split(":", 1)
        category = category.strip()
        keywords = [part.strip().lower() for part in keywords_blob.split(",") if part.strip()]
        if category and keywords:
            rules[category] = keywords
    return rules


def normalize_store_df(df: pd.DataFrame) -> pd.DataFrame:
    work = pd.DataFrame(df).copy()
    for col in STORE_COLUMNS:
        if col not in work.columns:
            work[col] = None
    work = work[STORE_COLUMNS].copy()
    work["description"] = work["description"].fillna("").astype(str)
    work["account"] = work["account"].fillna("").astype(str)
    work["amount"] = pd.to_numeric(work["amount"], errors="coerce")
    work["date"] = pd.to_datetime(work["date"], errors="coerce")
    work = work.loc[work["date"].notna() & work["amount"].notna()]
    work = work.loc[work["description"].str.strip() != ""]
    return work.reset_index(drop=True)


def load_transaction_store() -> pd.DataFrame:
    if not DB_FILE.exists():
        return pd.DataFrame(columns=STORE_COLUMNS)
    try:
        raw = pd.read_csv(DB_FILE)
    except Exception:
        return pd.DataFrame(columns=STORE_COLUMNS)
    return normalize_store_df(raw)


def append_transaction_store(df: pd.DataFrame) -> None:
    incoming = normalize_store_df(df)
    if incoming.empty:
        return
    DB_DIR.mkdir(parents=True, exist_ok=True)
    write_header = not DB_FILE.exists()
    incoming.to_csv(DB_FILE, mode="a", index=False, header=write_header)


def clear_transaction_store() -> None:
    if DB_FILE.exists():
        DB_FILE.unlink()


def load_rules_store(default_rules_text: str) -> str:
    if not RULES_FILE.exists():
        return default_rules_text
    try:
        saved = RULES_FILE.read_text(encoding="utf-8")
    except Exception:
        return default_rules_text
    return saved if saved.strip() else default_rules_text


def save_rules_store(rules_text: str) -> None:
    DB_DIR.mkdir(parents=True, exist_ok=True)
    RULES_FILE.write_text(rules_text, encoding="utf-8")


def canonical_columns(columns: Iterable[str]) -> dict[str, str]:
    lookup: dict[str, str] = {}
    for col in columns:
        lookup[col.strip().lower()] = col
    return lookup


def pick_column(lookup: dict[str, str], aliases: set[str]) -> str | None:
    for alias in aliases:
        if alias in lookup:
            return lookup[alias]
    return None


def parse_money(value: object) -> float | None:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None

    raw = str(value).strip()
    if not raw:
        return None

    raw = raw.replace(",", "")
    if raw.startswith("(") and raw.endswith(")"):
        raw = f"-{raw[1:-1]}"

    match = re.search(r"[-+]?\d+(?:\.\d+)?", raw)
    if not match:
        return None

    try:
        return float(match.group(0))
    except ValueError:
        return None


def parse_dates(value: pd.Series) -> pd.Series:
    parsed_values = [pd.to_datetime(item, errors="coerce") for item in value]
    primary = pd.Series(parsed_values, index=value.index)
    missing = primary.isna()
    if missing.any():
        secondary_values = [pd.to_datetime(item, errors="coerce", dayfirst=True) for item in value[missing]]
        primary.loc[missing] = secondary_values
    return primary


def looks_like_date_token(text: str) -> bool:
    return bool(
        re.search(
            r"\b(?:\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|\d{4}[/-]\d{1,2}[/-]\d{1,2}|\d{1,2}\s+[A-Za-z]{3,9}(?:\s+\d{2,4})?|[A-Za-z]{3,9}\s+\d{1,2}(?:,?\s*\d{2,4})?)\b",
            text,
        )
    )


def parse_date_token(text: str) -> pd.Timestamp | None:
    candidates = [
        text,
        re.sub(r"^(?:posted|transaction|value)\s*[:\-]?\s*", "", text, flags=re.I),
    ]
    for candidate in candidates:
        parsed = pd.to_datetime(candidate, errors="coerce", dayfirst=True)
        if not pd.isna(parsed):
            return pd.Timestamp(parsed)
    return None


def parse_money_token(text: str) -> float | None:
    if not text:
        return None
    cleaned = text.strip()
    if not re.search(r"\d", cleaned):
        return None
    return parse_money(cleaned)


def extract_account_from_pdf_text(text: str) -> str | None:
    patterns = [
        r"CARD\s*(?:NO\.?|NUMBER)?\s*[:\-]?\s*(\d[\d\s]{10,30}\d)",
        r"BANK\s*'?S\s*REF\s*(\d[\d\s]{10,30}\d)",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.I)
        if not match:
            continue
        candidate = re.sub(r"\s+", " ", match.group(1).strip())
        digits = re.sub(r"\D", "", candidate)
        if len(digits) >= 12:
            return candidate
    return None


def extract_pdf_account_identifier(page_text_samples: Sequence[str], fallback_account: str) -> str:
    sample = "\n".join(page_text_samples)
    extracted = extract_account_from_pdf_text(sample)
    return extracted if extracted is not None else fallback_account


def flatten_pdf_row(row: Sequence[object]) -> list[str]:
    flattened: list[str] = []
    for cell in row:
        if cell is None:
            continue
        text = str(cell).strip()
        if text:
            flattened.append(text)
    return flattened


def parse_pdf_row_from_cells(cells: Sequence[object], account: str) -> dict[str, object] | None:
    parts = flatten_pdf_row(cells)
    if not parts:
        return None

    joined = " | ".join(parts)
    date_value: pd.Timestamp | None = None
    amount_value: float | None = None

    for part in parts:
        if date_value is None and looks_like_date_token(part):
            date_value = parse_date_token(part)

    if date_value is None:
        return None

    debit_index: int | None = None
    credit_index: int | None = None
    amount_index: int | None = None
    balance_index: int | None = None

    lowered_parts = [part.lower() for part in parts]
    for index, part in enumerate(lowered_parts):
        if any(alias in part for alias in BALANCE_ALIASES):
            balance_index = index
        if any(alias in part for alias in DEBIT_ALIASES):
            debit_index = index
        if any(alias in part for alias in CREDIT_ALIASES):
            credit_index = index
        if any(alias in part for alias in AMOUNT_ALIASES):
            amount_index = index

    money_positions = [index for index, part in enumerate(parts) if parse_money_token(part) is not None]
    if amount_index is not None and amount_index < len(parts):
        amount_value = parse_money_token(parts[amount_index])
    elif debit_index is not None and credit_index is not None:
        debit_value = parse_money_token(parts[debit_index]) or 0.0
        credit_value = parse_money_token(parts[credit_index]) or 0.0
        amount_value = credit_value - debit_value
    elif money_positions:
        candidate_positions = money_positions
        if balance_index is not None:
            candidate_positions = [index for index in money_positions if index != balance_index]
        chosen_index = candidate_positions[0] if candidate_positions else money_positions[0]
        amount_value = parse_money_token(parts[chosen_index])

    if amount_value is None:
        return None

    description_bits: list[str] = []
    for index, part in enumerate(parts):
        if index in {debit_index, credit_index, amount_index, balance_index}:
            continue
        if parse_money_token(part) is not None:
            continue
        if looks_like_date_token(part):
            continue
        description_bits.append(part)

    description = " ".join(description_bits).strip(" |-\t")
    if not description:
        description = joined.strip()

    if not description:
        return None

    return {"date": date_value, "description": description, "amount": amount_value, "account": account}


def parse_pdf_table(table: Sequence[Sequence[object | None]], account: str) -> list[dict[str, object]]:
    if not table:
        return []

    header = [str(cell).strip().lower() if cell is not None else "" for cell in table[0]]
    header_lookup = canonical_columns(header)
    date_col = pick_column(header_lookup, DATE_ALIASES)
    desc_col = pick_column(header_lookup, DESC_ALIASES)
    amount_col = pick_column(header_lookup, AMOUNT_ALIASES)
    debit_col = pick_column(header_lookup, DEBIT_ALIASES)
    credit_col = pick_column(header_lookup, CREDIT_ALIASES)
    balance_col = pick_column(header_lookup, BALANCE_ALIASES)

    rows: list[dict[str, object]] = []
    body = table[1:] if date_col or desc_col or amount_col or debit_col or credit_col or balance_col else table
    for row in body:
        if date_col or desc_col or amount_col or debit_col or credit_col or balance_col:
            values = flatten_pdf_row(row)
            if len(values) < 2:
                continue
            pieces = values
            date_value = None
            description = None
            amount_value = None

            if date_col is not None and pieces:
                date_value = parse_date_token(pieces[header.index(date_col)])
            if desc_col is not None and header.index(desc_col) < len(pieces):
                description = pieces[header.index(desc_col)].strip()

            if amount_col is not None and header.index(amount_col) < len(pieces):
                amount_value = parse_money_token(pieces[header.index(amount_col)])
            elif debit_col is not None or credit_col is not None:
                debit_value = parse_money_token(pieces[header.index(debit_col)]) if debit_col is not None and header.index(debit_col) < len(pieces) else 0.0
                credit_value = parse_money_token(pieces[header.index(credit_col)]) if credit_col is not None and header.index(credit_col) < len(pieces) else 0.0
                amount_value = (credit_value or 0.0) - (debit_value or 0.0)

            if date_value is not None and description and amount_value is not None:
                rows.append({"date": date_value, "description": description, "amount": amount_value, "account": account})
                continue

        parsed = parse_pdf_row_from_cells(row, account)
        if parsed is not None:
            rows.append(parsed)
            logging.info(f"Parsed PDF row: {parsed}")

    return rows


def ocr_pdf_page(page: Any) -> str:
    if not OCR_AVAILABLE:
        return ""

    assert fitz is not None
    assert pytesseract is not None
    matrix = fitz.Matrix(2, 2)
    pixmap = page.get_pixmap(matrix=matrix, alpha=False)
    image = Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
    return pytesseract.image_to_string(image)


def standardize_csv(df: pd.DataFrame, fallback_account: str) -> pd.DataFrame:
    lookup = canonical_columns(df.columns)

    date_col = pick_column(lookup, DATE_ALIASES)
    desc_col = pick_column(lookup, DESC_ALIASES)
    amount_col = pick_column(lookup, AMOUNT_ALIASES)
    debit_col = pick_column(lookup, DEBIT_ALIASES)
    credit_col = pick_column(lookup, CREDIT_ALIASES)
    account_col = pick_column(lookup, ACCOUNT_ALIASES)
    type_col = pick_column(lookup, TYPE_ALIASES)

    if date_col is None or desc_col is None:
        raise ValueError("CSV needs at least a date and description column.")

    work = pd.DataFrame()
    work["date"] = parse_dates(df[date_col])
    work["description"] = df[desc_col].astype(str).str.strip()

    if amount_col is not None:
        work["amount"] = df[amount_col].map(parse_money)
    elif debit_col is not None or credit_col is not None:
        debit = df[debit_col].map(parse_money) if debit_col is not None else 0.0
        credit = df[credit_col].map(parse_money) if credit_col is not None else 0.0
        work["amount"] = pd.Series(credit).fillna(0.0) - pd.Series(debit).fillna(0.0)
    else:
        raise ValueError("CSV needs either an amount column or debit/credit columns.")

    work["amount"] = pd.to_numeric(work["amount"], errors="coerce")

    if type_col is not None and "amount" in work and (work["amount"].fillna(0) >= 0).all():
        type_text = df[type_col].astype(str).str.lower()
        debit_mask = type_text.str.contains(r"debit|withdraw|purchase|out|payment", regex=True)
        work.loc[debit_mask, "amount"] = -pd.to_numeric(work.loc[debit_mask, "amount"], errors="coerce")

    if account_col is not None:
        work["account"] = df[account_col].astype(str).str.strip().replace("", fallback_account)
    else:
        work["account"] = fallback_account

    work = work.dropna(subset=["date", "amount"]).reset_index(drop=True)
    work = work.loc[work["description"] != ""].copy()
    return pd.DataFrame(work)


def parse_csv_statement(uploaded_file: Any) -> ParseResult:
    account = uploaded_file.name.rsplit(".", 1)[0]
    try:
        df = pd.read_csv(uploaded_file, sep=None, engine="python")
    except Exception as exc:
        raise ValueError(f"Could not read CSV: {exc}") from exc

    standardized = standardize_csv(df, fallback_account=account)
    return ParseResult(account=account, df=standardized, parser="CSV")


def parse_pdf_line(line: str) -> tuple[pd.Timestamp, str, float] | None:
    date_match = re.match(r"^\s*(\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|\d{4}[/-]\d{1,2}[/-]\d{1,2})\s+(.*)$", line)
    if not date_match:
        return None

    date_str = date_match.group(1)
    remainder = date_match.group(2).strip()

    money_matches = list(re.finditer(r"[-+]?\(?\d{1,3}(?:,\d{3})*(?:\.\d{2})\)?", remainder))
    if not money_matches:
        return None

    chosen = money_matches[0]
    signed = [m for m in money_matches if any(ch in m.group(0) for ch in ["-", "+", "(", ")"])]
    if signed:
        chosen = signed[0]
    elif len(money_matches) >= 2:
        chosen = money_matches[-2]

    amount_token = chosen.group(0)
    desc = remainder[: chosen.start()].strip()
    if not desc:
        return None

    dt = parse_date_token(date_str)
    amount = parse_money(amount_token)
    if dt is None or amount is None:
        return None

    return dt, str(desc), amount


def extract_statement_year(page_text_samples: Sequence[str]) -> int | None:
    sample = "\n".join(page_text_samples)
    match = re.search(r"\b(\d{1,2}\s+[A-Za-z]{3,9}\s+(\d{4}))\b", sample)
    if not match:
        return None
    try:
        return int(match.group(2))
    except Exception:
        return None


def detect_bank_layout(page_text_samples: Sequence[str]) -> str | None:
    sample = "\n".join(page_text_samples).lower()
    if not sample.strip():
        return None

    bank_patterns: dict[str, list[str]] = {
        "DBS": [r"\bdbs\b", r"\bposb\b", r"development bank of singapore"],
        "UOB": [r"\buob\b", r"united overseas bank"],
    }

    best_bank: str | None = None
    best_score = 0
    for bank, patterns in bank_patterns.items():
        score = sum(1 for pattern in patterns if re.search(pattern, sample, flags=re.I))
        if score > best_score:
            best_score = score
            best_bank = bank

    return best_bank if best_score > 0 else None


def parse_dbs_pdf_line(line: str, statement_year: int | None = None) -> tuple[pd.Timestamp, str, float] | None:
    match = re.match(
        r"^\s*(\d{1,2}\s+[A-Za-z]{3,9}(?:\s+\d{2,4})?)\s+(.+?)\s+([-+]?\(?\d{1,3}(?:,\d{3})*(?:\.\d{2})\)?)(?:\s+(CR|DR))?\s*$",
        line,
        flags=re.I,
    )
    if not match:
        return None

    date_token = match.group(1).strip()
    desc = match.group(2).strip()
    amount_token = match.group(3)
    marker = (match.group(4) or "").upper()

    if not desc:
        return None

    # DBS lines often omit the year; infer from statement year when available.
    date_input = date_token
    if statement_year is not None and not re.search(r"\b\d{4}\b", date_token):
        date_input = f"{date_token} {statement_year}"

    dt = parse_date_token(date_input)
    amount = parse_money(amount_token)
    if dt is None or amount is None:
        return None

    # For DBS statement transaction lines, unmarked amounts are typically charges.
    signed_amount = -abs(amount)
    if marker == "CR":
        signed_amount = abs(amount)
    elif marker == "DR":
        signed_amount = -abs(amount)

    return dt, str(desc), signed_amount


def extract_dbs_new_transaction_lines(page_text: str, in_new_tx: bool) -> tuple[list[str], bool]:
    lines = page_text.splitlines()
    extracted: list[str] = []

    for raw in lines:
        line = raw.strip()
        if not line:
            continue

        upper = line.upper()
        if "NEW TRANSACTIONS" in upper:
            in_new_tx = True
            continue

        if not in_new_tx:
            continue

        if any(
            stop in upper
            for stop in [
                "SUB-TOTAL",
                "TOTAL:",
                "GRAND TOTAL",
                "DBS VISA/MASTERCARD/AMEX CARD - DBS POINTS SUMMARY",
            ]
        ):
            in_new_tx = False
            break

        # Keep only likely transaction lines in the active section.
        if not re.match(r"^\d{1,2}\s+[A-Za-z]{3,9}\b", line):
            continue

        if any(skip in upper for skip in ["BILL PAYMENT", "PREVIOUS BALANCE", "REF NO"]):
            continue

        extracted.append(line)

    return extracted, in_new_tx


def extract_dbs_account_label_from_line(text: str) -> str | None:
    line = text.strip()
    if not line:
        return None

    # Primary DBS card header format.
    primary = re.match(
        r"^(DBS\s+.+?)\s+CARD\s+NO\.:?\s*(\d[\d\s]{10,30}\d)\s*$",
        line,
        flags=re.I,
    )
    if primary:
        card_name = re.sub(r"\s+", " ", primary.group(1).strip())
        card_no = re.sub(r"\s+", " ", primary.group(2).strip())
        return f"{card_name} {card_no}"

    # Summary section fallback format (no explicit "CARD NO.").
    summary = re.match(
        r"^(DBS\s+.+?)\s+\$\s*[\d,]+\.\d{2}.*?(\d[\d\s]{10,30}\d)\s*$",
        line,
        flags=re.I,
    )
    if summary:
        card_name = re.sub(r"\s+", " ", summary.group(1).strip())
        card_no = re.sub(r"\s+", " ", summary.group(2).strip())
        return f"{card_name} {card_no}"

    return None


def parse_uob_pdf_line(line: str) -> tuple[pd.Timestamp, str, float] | None:
    return parse_uob_pdf_line_with_year(line)


def parse_uob_pdf_line_with_year(line: str, statement_year: int | None = None) -> tuple[pd.Timestamp, str, float] | None:
    cleaned = line.strip()
    if not cleaned:
        return None

    upper = cleaned.upper()
    if any(
        token in upper
        for token in [
            "REF NO.",
            "PREVIOUS BALANCE",
            "SUB TOTAL",
            "TOTAL BALANCE",
            "END OF TRANSACTION DETAILS",
            "POST TRANS",
            "DATE DATE SGD",
        ]
    ):
        return None

    # UOB card transactions typically follow: 13 JUN 12 JUN DESCRIPTION 123.45CR
    match = re.match(
        r"^\s*(\d{1,2}\s+[A-Za-z]{3,9})\s+(\d{1,2}\s+[A-Za-z]{3,9})\s+(.+?)\s+(\d{1,3}(?:,\d{3})*(?:\.\d{2}))\s*(CR|DR)?\s*$",
        cleaned,
        flags=re.I,
    )
    if not match:
        return None

    post_date_token = match.group(1).strip()
    desc = match.group(3).strip()
    amount_token = match.group(4)
    marker = (match.group(5) or "").upper()

    if not desc:
        return None

    date_input = post_date_token
    if statement_year is not None and not re.search(r"\b\d{4}\b", post_date_token):
        date_input = f"{post_date_token} {statement_year}"

    dt = parse_date_token(date_input)
    amount = parse_money(amount_token)
    if dt is None or amount is None:
        return None

    # UOB transactions are charges unless explicitly marked as CR.
    signed_amount = -abs(amount)
    if marker == "CR":
        signed_amount = abs(amount)
    elif marker == "DR":
        signed_amount = -abs(amount)

    return dt, str(desc), signed_amount


def extract_uob_card_number(text: str) -> str | None:
    # Accept compact/garbled separators from PDF extraction and normalize to ####-####-####-####.
    match = re.search(r"((?:\d{4}\D?){3}\d{4})", text)
    if not match:
        return None
    digits = re.sub(r"\D", "", match.group(1))
    if len(digits) != 16:
        return None
    return f"{digits[0:4]}-{digits[4:8]}-{digits[8:12]}-{digits[12:16]}"


def is_likely_uob_card_name_line(text: str) -> bool:
    line = text.strip()
    if not line or re.search(r"\d", line):
        return False
    if line != line.upper():
        return False
    if len(line) > 40:
        return False
    upper = line.upper()
    blocked = {
        "PAGE",
        "POST TRANS",
        "DATE",
        "DESCRIPTION OF TRANSACTION",
        "TRANSACTION AMOUNT",
        "STATEMENT SUMMARY",
        "PAYMENT SUMMARY",
        "SUMMARY",
        "CONTACT US",
        "CARD NAME",
        "CARD NUMBER",
        "NAME ON CARD",
        "AMOUNT TO",
        "MINIMUM PAYMENT",
        "PAY SGD",
        "PAYMENT SGD",
    }
    if any(token in upper for token in blocked):
        return False
    if not any(keyword in upper for keyword in ["VISA", "MASTERCARD", "AMEX", "EVOL", "CARD"]):
        return False
    return bool(re.search(r"[A-Z]", upper))


def build_uob_account_label(card_name: str | None, card_number: str) -> str:
    if card_name and card_name.strip():
        return f"{card_name.strip()} {card_number}"
    return card_number


def extract_uob_card_map(page_text_samples: Sequence[str]) -> dict[str, str]:
    card_map: dict[str, str] = {}
    sample = "\n".join(page_text_samples)
    for line in sample.splitlines():
        raw = line.strip()
        if not raw:
            continue
        card_no = extract_uob_card_number(raw)
        if card_no is None:
            continue
        name_part = raw.split(card_no, 1)[0].strip()
        if not name_part:
            continue
        if is_likely_uob_card_name_line(name_part):
            card_map[name_part] = card_no
    return card_map


def get_pdf_line_parsers(detected_bank: str | None) -> list:
    if detected_bank == "DBS":
        return [parse_dbs_pdf_line, parse_pdf_line]
    if detected_bank == "UOB":
        return [parse_uob_pdf_line, parse_pdf_line]
    return [parse_pdf_line]


def parse_pdf_statement(uploaded_file: Any) -> ParseResult:
    fallback_account = uploaded_file.name.rsplit(".", 1)[0]

    try:
        pdf_bytes = uploaded_file.read()
        uploaded_file.seek(0)
    except Exception as exc:
        raise ValueError(f"Could not read PDF bytes: {exc}") from exc

    rows: list[dict[str, object]] = []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        sample_pages = [page.extract_text() or "" for page in pdf.pages[:2]]
        account = extract_pdf_account_identifier(sample_pages, fallback_account=fallback_account)
        detected_bank = detect_bank_layout(sample_pages)
        statement_year = extract_statement_year(sample_pages)
        uob_card_map = extract_uob_card_map(sample_pages) if detected_bank == "UOB" else {}
        known_uob_cards = set(uob_card_map.values())
        line_parsers = get_pdf_line_parsers(detected_bank)
        use_table_parser = detected_bank not in {"DBS", "UOB"}
        dbs_in_new_tx = False
        dbs_current_account = account
        uob_current_account = account
        uob_pending_card_name: str | None = None

        for page in pdf.pages:
            if use_table_parser:
                tables = page.extract_tables(
                    {
                        "vertical_strategy": "lines",
                        "horizontal_strategy": "lines",
                        "snap_tolerance": 4,
                        "join_tolerance": 4,
                        "edge_min_length": 3,
                    }
                ) or []

                for table in tables:
                    rows.extend(parse_pdf_table(table, account))

            page_text = page.extract_text() or ""
            if page_text.strip():
                text_lines = page_text.splitlines()
                if detected_bank == "DBS":
                    for raw in text_lines:
                        label = extract_dbs_account_label_from_line(raw)
                        if label is not None:
                            dbs_current_account = label
                    text_lines, dbs_in_new_tx = extract_dbs_new_transaction_lines(page_text, dbs_in_new_tx)

                for line in text_lines:
                    if detected_bank == "UOB":
                        stripped = line.strip()
                        upper_line = stripped.upper()
                        if is_likely_uob_card_name_line(stripped):
                            uob_pending_card_name = stripped
                            mapped = uob_card_map.get(stripped)
                            if mapped is not None:
                                uob_current_account = build_uob_account_label(stripped, mapped)

                        card_no = extract_uob_card_number(stripped)
                        if card_no is not None:
                            is_ref_line = "REF NO" in upper_line
                            is_txn_line = bool(re.match(r"^\d{1,2}\s+[A-Za-z]{3,9}\b", stripped))
                            is_known_card = card_no in known_uob_cards
                            if not is_ref_line and (is_known_card or not is_txn_line):
                                inline_name = stripped.split(card_no, 1)[0].strip()
                                card_name = None
                                if inline_name and is_likely_uob_card_name_line(inline_name):
                                    card_name = inline_name
                                elif uob_pending_card_name and is_likely_uob_card_name_line(uob_pending_card_name):
                                    card_name = uob_pending_card_name
                                uob_current_account = build_uob_account_label(card_name, card_no)
                                uob_pending_card_name = None

                    parsed = None
                    for parser in line_parsers:
                        if parser is parse_dbs_pdf_line:
                            parsed = parser(line, statement_year=statement_year)
                        elif parser is parse_uob_pdf_line:
                            parsed = parse_uob_pdf_line_with_year(line, statement_year=statement_year)
                        else:
                            parsed = parser(line)
                        if parsed is not None:
                            break
                    if not parsed:
                        continue
                    dt, desc, amount = parsed
                    row_account = account
                    if detected_bank == "DBS":
                        row_account = dbs_current_account
                    elif detected_bank == "UOB":
                        row_account = uob_current_account
                    rows.append({"date": dt, "description": desc, "amount": amount, "account": row_account})

            if rows:
                continue

            if OCR_AVAILABLE:
                assert fitz is not None
                with fitz.open(stream=pdf_bytes, filetype="pdf") as fitz_doc:
                    ocr_text = ocr_pdf_page(fitz_doc[page.page_number - 1])
                for line in ocr_text.splitlines():
                    parsed = None
                    for parser in line_parsers:
                        if parser is parse_dbs_pdf_line:
                            parsed = parser(line, statement_year=statement_year)
                        elif parser is parse_uob_pdf_line:
                            parsed = parse_uob_pdf_line_with_year(line, statement_year=statement_year)
                        else:
                            parsed = parser(line)
                        if parsed is not None:
                            break
                    if not parsed:
                        continue
                    dt, desc, amount = parsed
                    row_account = account
                    if detected_bank == "DBS":
                        row_account = dbs_current_account
                    elif detected_bank == "UOB":
                        row_account = uob_current_account
                    rows.append({"date": dt, "description": desc, "amount": amount, "account": row_account})

    if not rows:
        if not OCR_AVAILABLE:
            raise ValueError(
                "No transactions detected in PDF. Install the Tesseract executable to enable OCR, or export CSV from the bank portal."
            )
        raise ValueError(
            "No transactions detected in PDF. OCR ran, but the layout was still not recognized. Try a bank CSV export."
        )
    parser_name = "PDF" if detected_bank is None else f"PDF-{detected_bank}"
    return ParseResult(account=account, df=pd.DataFrame(rows), parser=parser_name)


def categorize_transaction(text: str, rules: dict[str, list[str]]) -> str:
    sample = text.lower()
    for category, keywords in rules.items():
        if any(keyword in sample for keyword in keywords):
            return category
    return "Uncategorized"


def enrich_transactions(df: pd.DataFrame, rules: dict[str, list[str]]) -> pd.DataFrame:
    work = df.copy()
    work["date"] = pd.to_datetime(work["date"], errors="coerce")
    work["amount"] = pd.to_numeric(work["amount"], errors="coerce")
    work = work.loc[work["date"].notna() & work["amount"].notna()].copy()
    work["description"] = work["description"].fillna("").astype(str)
    work = work.loc[work["description"].str.strip() != ""].copy()
    work["category"] = work["description"].map(lambda text: categorize_transaction(str(text), rules))
    work["month"] = work["date"].dt.to_period("M").astype(str)
    work["spend"] = work["amount"].where(work["amount"] < 0, 0).abs()
    return pd.DataFrame(work).sort_values(by="date")


def build_dashboard_figures(df: pd.DataFrame) -> dict[str, go.Figure]:
    color_sequence = [
        "#1f77b4",
        "#ff7f0e",
        "#2ca02c",
        "#d62728",
        "#9467bd",
        "#8c564b",
        "#e377c2",
        "#7f7f7f",
        "#bcbd22",
        "#17becf",
    ]

    cat = (
        df.groupby("category", as_index=False)
        .agg(spend=("spend", "sum"))
        .sort_values(by="spend", ascending=False)
    )
    cat_fig = px.bar(
        cat,
        x="category",
        y="spend",
        color="category",
        color_discrete_sequence=color_sequence,
        template="plotly",
    )

    monthly = df.groupby("month", as_index=False).agg(spend=("spend", "sum"))
    monthly_fig = px.bar(
        monthly,
        x="month",
        y="spend",
        template="plotly",
    )
    monthly_fig.update_traces(marker_color="#1f77b4")

    account_mix = df.groupby("account", as_index=False).agg(spend=("spend", "sum"))
    account_fig = px.pie(
        account_mix,
        names="account",
        values="spend",
        color_discrete_sequence=color_sequence,
        template="plotly",
    )

    monthly_cat = (
        df.groupby(["month", "category"], as_index=False)
        .agg(spend=("spend", "sum"))
        .sort_values(by="month")
    )
    monthly_cat_fig = px.area(
        monthly_cat,
        x="month",
        y="spend",
        color="category",
        color_discrete_sequence=color_sequence,
        template="plotly",
    )

    return {
        "spending_by_category": cat_fig,
        "monthly_spending_trend": monthly_fig,
        "account_distribution": account_fig,
        "monthly_category_mix": monthly_cat_fig,
    }


def build_monthly_category_summary(df: pd.DataFrame) -> pd.DataFrame:
    summary = df.groupby(["month", "category"], as_index=False).agg(spend=("spend", "sum"))
    summary = summary.sort_values(by="spend", ascending=False)
    summary = summary.sort_values(by="month")
    return summary


def figure_to_png_bytes(fig: go.Figure) -> bytes:
    try:
        return fig.to_image(format="png", width=1400, height=900, scale=2)
    except Exception as exc:  # pragma: no cover - depends on runtime image backend
        raise RuntimeError(
            "Chart export is unavailable. Install the kaleido package to enable PNG downloads."
        ) from exc


def build_chart_export_bundle(figures: dict[str, go.Figure]) -> bytes:
    bundle = io.BytesIO()
    with zipfile.ZipFile(bundle, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, fig in figures.items():
            archive.writestr(f"{name}.png", figure_to_png_bytes(fig))
    bundle.seek(0)
    return bundle.getvalue()
