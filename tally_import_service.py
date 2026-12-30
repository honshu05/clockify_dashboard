"""
Terranix Tally Import Service (integrated into Clockify Dashboard).

Provides the complete TallyImport workflow:
1. Universal ledger list import: Excel (.xlsx/.xls), CSV (with column selection),
   plain text (.txt), and Tally Masters XML (.xml).
2. Stage 1: Build exact Tallyimport-format review Excel from either dashboard
   collated data (by month) or uploaded Clockify CSVs & bank/CC statements.
3. Stage 2: Pre-flight check of reviewed Excel (suspense, unknown ledgers,
   duplicates, Debit==Credit balance, per-voucher balance).
4. XML Export: Generate verified UTF-16 LE BOM Tally XML (combined or split per month ZIP).

All runtime ledger data and generated files are stored in the gitignored
`tally_import_data/` directory.
"""

from __future__ import annotations

import codecs
import datetime
import io
import json
import os
import re
import sys
import tempfile
import uuid
import xml.etree.ElementTree as ET
import zipfile
try:
    from defusedxml import ElementTree as SafeET  # type: ignore
except ImportError:
    SafeET = None
from collections import Counter
from decimal import Decimal, ROUND_HALF_UP
from typing import Any
from xml.sax.saxutils import escape as xml_escape

MAX_UPLOAD_FILE_BYTES = 12 * 1024 * 1024
MAX_XLSX_UNCOMPRESSED_BYTES = 100 * 1024 * 1024
MAX_ZIP_BOMB_RATIO = 100
_FORMULA_PREFIXES = ("=", "+", "@", "\t", "\r")


def _safe_xml_fromstring(xml_text: str) -> ET.Element:
    """Parse XML safely blocking DTDs, external entities, and billion-laughs bombs (CWE-611/776)."""
    if re.search(r"<!\s*(DOCTYPE|ENTITY)\b", xml_text, flags=re.IGNORECASE):
        raise ValueError("Unsafe XML rejected: DTD / ENTITY declarations are not allowed.")
    if SafeET is not None:
        return SafeET.fromstring(xml_text)
    return ET.fromstring(xml_text)


def _check_xlsx_zip_bomb(raw: bytes, filename: str) -> None:
    """Reject spoofed non-zip .xlsx files and decompression bombs (CWE-409/434)."""
    if len(raw) > MAX_UPLOAD_FILE_BYTES:
        raise ValueError(f"File '{os.path.basename(filename)}' exceeds the {MAX_UPLOAD_FILE_BYTES // (1024 * 1024)} MB limit.")
    ext = os.path.splitext(filename.lower())[1]
    if ext == ".xlsx":
        if not zipfile.is_zipfile(io.BytesIO(raw)):
            raise ValueError("Invalid .xlsx file (file content does not match Excel OpenXML format).")
        total_uncomp = 0
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            for info in zf.infolist():
                total_uncomp += info.file_size
                if total_uncomp > MAX_XLSX_UNCOMPRESSED_BYTES:
                    raise ValueError("Excel archive exceeds safe uncompressed size limit (possible zip bomb).")
                if info.compress_size > 0 and (info.file_size / info.compress_size) > MAX_ZIP_BOMB_RATIO:
                    raise ValueError("Excel archive has suspicious compression ratio (possible zip bomb).")


def _check_text_not_binary(raw: bytes, filename: str) -> None:
    """Reject binary executables/images disguised with .txt or .csv extension (CWE-434)."""
    # UTF-16 legitimately contains NUL bytes — allow only if proper BOM is present.
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return
    if b"\x00" in raw[:8192]:
        raise ValueError(f"File '{os.path.basename(filename)}' appears to be binary, not plain text/CSV.")


def _starts_like_formula(text: str) -> bool:
    return bool(text) and text[0] in _FORMULA_PREFIXES


def _xml_safe(value: Any) -> str:
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", str(value or ""))
    return xml_escape(cleaned)


def _write_safe_text_cell(ws: Any, row_idx: int, col_idx: int, value: str) -> None:
    """Store untrusted strings explicitly as text ('@') so Excel never executes formulas/DDE (CWE-1236)."""
    cell = ws.cell(row=row_idx, column=col_idx, value=str(value or ""))
    cell.data_type = "s"
    cell.number_format = "@"


def _q2(val: Any) -> Decimal:
    """Quantize a number to exact 2-decimal paise using HALF_UP rounding."""
    return Decimal(str(val)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import PatternFill
from openpyxl.worksheet.datavalidation import DataValidation

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "tally_import_data")
EXPORTS_DIR = os.path.join(DATA_DIR, "exports")
CLOCKIFY_EXPORT_DIR = os.path.join(BASE_DIR, "Clockify export")
COLLATED_CSV = os.path.join(CLOCKIFY_EXPORT_DIR, "collated_timesheet_data.csv")
LATEST_REVIEW_XLSX = os.path.join(EXPORTS_DIR, "latest_review.xlsx")
EXTERNAL_TALLYIMPORT_DIR = os.environ.get(
    "TALLYIMPORT_DIR",
    os.path.join(os.path.dirname(BASE_DIR), "Tallyimport"),
)

LEDGER_FILES = {
    "clockify": os.path.join(DATA_DIR, "clockify_ledgers.json"),
    "payment": os.path.join(DATA_DIR, "payment_ledgers.json"),
}


def _ensure_dirs() -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(EXPORTS_DIR, exist_ok=True)


def _norm(s: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def _clean_str(v: Any) -> str:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return ""
    s = str(v).strip()
    if s.lower() == "nan":
        return ""
    return s


# ---------------------------------------------------------------------------
# Ledger store (persisted locally in gitignored tally_import_data/)
# ---------------------------------------------------------------------------

def load_ledger_store(kind: str = "clockify") -> dict[str, Any]:
    _ensure_dirs()
    kind = "payment" if str(kind).lower() == "payment" else "clockify"
    path = LEDGER_FILES[kind]
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict) or not isinstance(data.get("ledgers"), list):
                raise ValueError("Invalid ledger store structure.")
        except (json.JSONDecodeError, ValueError) as exc:
            # Fail loudly with a clear actionable error (never silent 500 or silent data loss)
            raise ValueError(f"Saved {kind} ledger file is corrupted ({exc}). Please re-import your ledger list in Step 1.") from exc
    else:
        data = {
            "kind": kind,
            "ledgers": [],
            "emp_aliases": {},
            "proj_aliases": {},
            "aliases": {},
            "source_file": "",
            "imported_at": "",
        }
    if "Suspense A/c" not in data["ledgers"]:
        data["ledgers"].append("Suspense A/c")
    return data


def _atomic_write_json(path: str, data: dict[str, Any]) -> None:
    """Write JSON atomically via temp file + os.replace so crashes cannot truncate state."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".ti_json_", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def save_ledger_store(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    _ensure_dirs()
    kind = "payment" if str(kind).lower() == "payment" else "clockify"
    ledgers = []
    seen = set()
    for x in payload.get("ledgers", []):
        val = _clean_str(x)
        if val and val not in seen:
            ledgers.append(val)
            seen.add(val)
    if "Suspense A/c" not in seen:
        ledgers.append("Suspense A/c")
    data = {
        "kind": kind,
        "ledgers": ledgers,
        "emp_aliases": payload.get("emp_aliases", {}),
        "proj_aliases": payload.get("proj_aliases", {}),
        "aliases": payload.get("aliases", {}),
        "source_file": os.path.basename(str(payload.get("source_file", "")).replace("\\", "/"))[:120],
        "imported_at": datetime.datetime.now().isoformat(timespec="seconds"),
    }
    _atomic_write_json(LEDGER_FILES[kind], data)
    return data


def get_ledger_summary(kind: str = "clockify") -> dict[str, Any]:
    store = load_ledger_store(kind)
    return {
        "kind": store["kind"],
        "ledger_count": len(store["ledgers"]),
        "emp_alias_count": len(store.get("emp_aliases", {})),
        "proj_alias_count": len(store.get("proj_aliases", {})),
        "alias_count": len(store.get("aliases", {})),
        "source_file": store.get("source_file", ""),
        "imported_at": store.get("imported_at", ""),
        "ledgers": store["ledgers"],
    }


# ---------------------------------------------------------------------------
# Multi-format ledger parsing (xlsx, xls, csv, txt, xml)
# ---------------------------------------------------------------------------

def _decode_text_bytes(raw: bytes) -> str:
    if raw.startswith(codecs.BOM_UTF16_LE):
        return raw[2:].decode("utf-16le", errors="replace")
    if raw.startswith(codecs.BOM_UTF16_BE):
        return raw[2:].decode("utf-16be", errors="replace")
    if raw.startswith(codecs.BOM_UTF8):
        return raw[3:].decode("utf-8", errors="replace")
    for enc in ("utf-8", "latin1", "cp1252", "utf-16"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", errors="replace")


def _extract_xml_ledgers(raw: bytes) -> list[str]:
    text = _decode_text_bytes(raw)
    # Replace invalid XML control characters often found in Tally exports with spaces
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", text)
    found: list[str] = []
    seen: set[str] = set()

    def add(name: str) -> None:
        v = re.sub(r"\s+", " ", _clean_str(name))
        if v and v not in seen:
            found.append(v)
            seen.add(v)

    try:
        root = _safe_xml_fromstring(text)
        for el in root.iter():
            tag = el.tag.split("}")[-1].upper()
            if tag == "LEDGER":
                if el.attrib.get("NAME"):
                    add(el.attrib["NAME"])
                for child in el:
                    ctag = child.tag.split("}")[-1].upper()
                    if ctag == "NAME" and child.text:
                        add(child.text)
            elif tag == "LEDGERNAME" and el.text:
                add(el.text)
    except ValueError:
        raise
    except ET.ParseError:
        # Fallback regex extraction for partial/malformed Tally XML exports (safe: DTD already blocked above)
        for m in re.finditer(r'<LEDGER[^>]*\bNAME="([^"]+)"', text, flags=re.IGNORECASE):
            add(xml_unescape_basic(m.group(1)))
        for m in re.finditer(r"<LEDGERNAME>([^<]+)</LEDGERNAME>", text, flags=re.IGNORECASE):
            add(xml_unescape_basic(m.group(1)))
    return found


def xml_unescape_basic(s: str) -> str:
    return (
        s.replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", '"')
        .replace("&apos;", "'")
    )


def _auto_detect_columns(columns: list[str]) -> dict[str, str]:
    ledger_col = ""
    alias_col = ""
    type_col = ""
    for c in columns:
        cl = c.lower()
        if not ledger_col and any(k in cl for k in ["tally", "suggested", "ledger"]):
            ledger_col = c
        if not alias_col and any(k in cl for k in ["clockify", "alias", "source"]):
            alias_col = c
        if not type_col and any(k in cl for k in ["type", "category", "group"]):
            type_col = c
    if not ledger_col and columns:
        ledger_col = columns[0]
    return {"ledger_col": ledger_col, "alias_col": alias_col, "type_col": type_col}


def _read_tabular_bytes(raw: bytes, filename: str, sheet_name: str | None = None) -> tuple[pd.DataFrame, list[str]]:
    ext = os.path.splitext(filename.lower())[1]
    if ext in (".xlsx", ".xls"):
        _check_xlsx_zip_bomb(raw, filename)
        xl = pd.ExcelFile(io.BytesIO(raw))
        sheets = xl.sheet_names
        chosen = sheet_name if sheet_name in sheets else sheets[0]
        df = xl.parse(chosen)
        df.columns = [str(c).strip() for c in df.columns]
        return df, sheets
    if ext == ".csv":
        _check_text_not_binary(raw, filename)
        text = _decode_text_bytes(raw)
        df = pd.read_csv(io.StringIO(text))
        df.columns = [str(c).strip() for c in df.columns]
        return df, []
    raise ValueError(f"Unsupported tabular format: {ext}")


def inspect_ledger_file(raw: bytes, filename: str, sheet_name: str | None = None) -> dict[str, Any]:
    """Inspect an uploaded ledger file and return preview + columns for user mapping."""
    ext = os.path.splitext(filename.lower())[1]
    if ext in (".xlsx", ".xls", ".csv"):
        df, sheets = _read_tabular_bytes(raw, filename, sheet_name)
        cols = [str(c) for c in df.columns]
        sample = []
        for _, r in df.head(8).iterrows():
            sample.append({c: _clean_str(r.get(c)) for c in cols})
        return {
            "format": ext.lstrip("."),
            "filename": filename,
            "sheets": sheets,
            "selected_sheet": sheet_name if sheet_name in sheets else (sheets[0] if sheets else ""),
            "columns": cols,
            "row_count": int(len(df)),
            "sample_rows": sample,
            "suggested": _auto_detect_columns(cols),
            "requires_column_selection": True,
        }
    if ext == ".txt":
        _check_text_not_binary(raw, filename)
        text = _decode_text_bytes(raw)
        lines = [_clean_str(ln) for ln in text.splitlines() if _clean_str(ln)]
        return {
            "format": "txt",
            "filename": filename,
            "sheets": [],
            "columns": [],
            "row_count": len(lines),
            "preview_ledgers": lines[:25],
            "requires_column_selection": False,
        }
    if ext == ".xml":
        ledgers = _extract_xml_ledgers(raw)
        return {
            "format": "xml",
            "filename": filename,
            "sheets": [],
            "columns": [],
            "row_count": len(ledgers),
            "preview_ledgers": ledgers[:25],
            "requires_column_selection": False,
        }
    raise ValueError(f"Unsupported ledger file type '{ext}'. Use .xlsx, .xls, .csv, .txt, or .xml.")


def import_ledger_file(
    raw: bytes,
    filename: str,
    kind: str = "clockify",
    sheet_name: str | None = None,
    ledger_col: str | None = None,
    alias_col: str | None = None,
    type_col: str | None = None,
    no_header: bool = False,
) -> dict[str, Any]:
    """Parse and persist a ledger list (replacing active list for `kind`)."""
    ext = os.path.splitext(filename.lower())[1]
    ledgers: list[str] = []
    emp_aliases: dict[str, str] = {}
    proj_aliases: dict[str, str] = {}
    aliases: dict[str, str] = {}

    if ext in (".xlsx", ".xls", ".csv"):
        if no_header:
            if ext in (".xlsx", ".xls"):
                _check_xlsx_zip_bomb(raw, filename)
                xl = pd.ExcelFile(io.BytesIO(raw))
                chosen = sheet_name if sheet_name in xl.sheet_names else xl.sheet_names[0]
                df = xl.parse(chosen, header=None)
            else:
                _check_text_not_binary(raw, filename)
                df = pd.read_csv(io.StringIO(_decode_text_bytes(raw)), header=None)
            ledgers = [_clean_str(x) for x in df.iloc[:, 0].tolist() if _clean_str(x)]
        else:
            df, _ = _read_tabular_bytes(raw, filename, sheet_name)
            cols = list(df.columns)
            if not ledger_col or ledger_col not in cols:
                raise ValueError(f"Selected ledger column '{ledger_col}' not found. Available: {cols}")
            for _, r in df.iterrows():
                led = _clean_str(r.get(ledger_col))
                if not led:
                    continue
                ledgers.append(led)
                if alias_col and alias_col in cols:
                    al = _clean_str(r.get(alias_col))
                    if al:
                        typ = _clean_str(r.get(type_col)).lower() if (type_col and type_col in cols) else ""
                        if "emp" in typ or "user" in typ or "staff" in typ:
                            emp_aliases[al] = led
                        elif "proj" in typ or "exp" in typ:
                            proj_aliases[al] = led
                        aliases[al] = led
    elif ext == ".txt":
        _check_text_not_binary(raw, filename)
        text = _decode_text_bytes(raw)
        ledgers = [_clean_str(ln) for ln in text.splitlines() if _clean_str(ln)]
    elif ext == ".xml":
        ledgers = _extract_xml_ledgers(raw)
    else:
        raise ValueError(f"Unsupported ledger file type '{ext}'.")

    if not ledgers:
        raise ValueError("No ledger names found in the uploaded file.")

    saved = save_ledger_store(kind, {
        "ledgers": ledgers,
        "emp_aliases": emp_aliases,
        "proj_aliases": proj_aliases,
        "aliases": aliases,
        "source_file": os.path.basename(str(filename).replace("\\", "/")),
    })
    return get_ledger_summary(saved["kind"])


# ---------------------------------------------------------------------------
# Smart Matching (alias-first, exact normalized second, Suspense otherwise)
# ---------------------------------------------------------------------------

def _match_user_ledger(raw_user: str, store: dict[str, Any]) -> tuple[str, str]:
    u = _clean_str(raw_user)
    ledgers = store["ledgers"]
    emp_aliases = store.get("emp_aliases", {})
    aliases = store.get("aliases", {})

    # 1. Exact alias map
    if u in emp_aliases:
        return emp_aliases[u], "alias"
    for k, v in emp_aliases.items():
        if k.strip().lower() == u.lower():
            return v, "alias"
    if u in aliases:
        return aliases[u], "alias"

    # 2. Exact normalized match against non-expense ledgers
    u_norm = _norm(u).replace("y", "i")
    for led in ledgers:
        if "(exp)" in led.lower() or led == "Suspense A/c":
            continue
        if _norm(led).replace("y", "i") == u_norm:
            return led, "exact"

    return "Suspense A/c", "suspense"


def _match_project_ledger(raw_proj: str, store: dict[str, Any]) -> tuple[str, str]:
    p = _clean_str(raw_proj)
    ledgers = store["ledgers"]
    proj_aliases = store.get("proj_aliases", {})
    aliases = store.get("aliases", {})

    # 1. Exact alias map
    if p in proj_aliases:
        return proj_aliases[p], "alias"
    for k, v in proj_aliases.items():
        if k.strip().lower() == p.lower():
            return v, "alias"
    if p in aliases:
        return aliases[p], "alias"

    # 2. Exact normalized match stripping project code prefix & (Exp)
    clean_p = p.split("-", 1)[1].strip() if "-" in p else p
    p_norm = _norm(clean_p)
    for led in ledgers:
        if led == "Suspense A/c":
            continue
        if _norm(led.replace("(Exp)", "")) == p_norm:
            return led, "exact"

    return "Suspense A/c", "suspense"


# ---------------------------------------------------------------------------
# Stage 1: Collated months & uploaded statements -> exact Tallyimport Excel
# ---------------------------------------------------------------------------

def list_available_months() -> list[dict[str, Any]]:
    if not os.path.exists(COLLATED_CSV):
        return []
    df = pd.read_csv(COLLATED_CSV, usecols=["Start Date", "Billable Amount", "import_batch"], low_memory=False)
    df["dt"] = pd.to_datetime(df["Start Date"], format="%d/%m/%Y", errors="coerce")
    df["amt"] = pd.to_numeric(df["Billable Amount"], errors="coerce").fillna(0.0)
    df = df[df["dt"].notna()].copy()
    df["ym"] = df["dt"].dt.to_period("M").astype(str)
    g = (
        df.groupby("ym", as_index=False)
        .agg(rows=("amt", "count"), amount=("amt", "sum"))
        .sort_values("ym", ascending=False)
        .head(18)
    )
    return [
        {"ym": r["ym"], "rows": int(r["rows"]), "amount": round(float(r["amount"]), 2)}
        for _, r in g.iterrows()
    ]


def _month_end_str(ym: str) -> str:
    y, m = int(ym.split("-")[0]), int(ym.split("-")[1])
    next_m = datetime.date(y + (m // 12), (m % 12) + 1, 1)
    last_d = next_m - datetime.timedelta(days=1)
    return last_d.strftime("%d-%m-%Y")


def _try_import_tallyimport_app():
    if os.path.isdir(EXTERNAL_TALLYIMPORT_DIR) and EXTERNAL_TALLYIMPORT_DIR not in sys.path:
        sys.path.insert(0, EXTERNAL_TALLYIMPORT_DIR)
    try:
        import app as tally_app  # type: ignore
        return tally_app
    except Exception:
        return None


def _parse_clockify_csv_bytes(
    raw: bytes,
    filename: str,
    store: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    df = None
    for enc in ("utf-8-sig", "utf-8", "latin1", "utf-16"):
        try:
            df = pd.read_csv(io.BytesIO(raw), encoding=enc)
            df.columns = [str(c).strip().replace('"', "").replace("'", "") for c in df.columns]
            if any("project" in c.lower() for c in df.columns):
                break
        except Exception:
            continue
    skipped = {"zero_rows": 0, "negative_rows": 0, "invalid_rows": 0}
    if df is None:
        return [], skipped
    proj_col = next((c for c in df.columns if "project" in c.lower() and "manager" not in c.lower()), "Project")
    user_col = next((c for c in df.columns if "user" in c.lower() or "employee" in c.lower()), "User")
    amt_col = next((c for c in df.columns if "amount" in c.lower()), "Amount (₹)")

    date_match = re.search(r"-(\d{2})_(\d{2})_(\d{4})", filename)
    default_date = f"{date_match.group(1)}-{date_match.group(2)}-{date_match.group(3)}" if date_match else datetime.date.today().strftime("%d-%m-%Y")

    out = []
    for _, row in df.iterrows():
        proj = _clean_str(row.get(proj_col))
        user = _clean_str(row.get(user_col))
        if not user:
            continue
        raw_amt = row.get(amt_col, None)
        if pd.isna(raw_amt) or _clean_str(raw_amt) == "":
            skipped["invalid_rows"] += 1
            continue
        if isinstance(raw_amt, str):
            raw_amt = re.sub(r"[^\d.\-]", "", raw_amt)
        try:
            amt_d = _q2(raw_amt)
        except Exception:
            skipped["invalid_rows"] += 1
            continue
        if amt_d == Decimal("0.00"):
            skipped["zero_rows"] += 1
            continue
        if amt_d < Decimal("0.00"):
            skipped["negative_rows"] += 1
            continue
        amt = float(amt_d)
        lf, _ = _match_project_ledger(proj, store)
        lt, _ = _match_user_ledger(user, store)
        out.append({
            "date": default_date,
            "description": f"Time report: {proj} - User: {user}",
            "debit": amt,
            "credit": amt,
            "ledger_from": lf,
            "ledger_to": lt,
        })
    return out, skipped


def _is_bank_cash_ledger(ledger_name: str) -> bool:
    nl = ledger_name.lower().strip()
    if "suspense" in nl:
        return False
    return any(kw in nl for kw in ("bank", "credit card", "cash", "boi", "kotak", "hdfc"))


def _is_clockify_csv_bytes(raw: bytes, filename: str) -> bool:
    """Detect Clockify summary CSV by filename OR header columns."""
    fn_low = filename.lower()
    if not fn_low.endswith(".csv"):
        return False
    if "clockify" in fn_low:
        return True
    try:
        head = _decode_text_bytes(raw[:4096]).splitlines()[0].lower()
        return ("project" in head) and ("user" in head or "employee" in head) and ("amount" in head)
    except Exception:
        return False


def build_review_excel(
    selected_months: list[str] | None = None,
    uploaded_files: list[tuple[str, bytes]] | None = None,
) -> dict[str, Any]:
    """Generate exact Tallyimport-format review Excel and cache it at LATEST_REVIEW_XLSX."""
    _ensure_dirs()
    clk_store = load_ledger_store("clockify")
    pay_store = load_ledger_store("payment")
    clockify_entries: list[dict[str, Any]] = []
    bank_entries: list[dict[str, Any]] = []
    skipped_files: list[str] = []
    skipped_rows = {"zero_rows": 0, "negative_rows": 0, "invalid_rows": 0}

    # 1. From dashboard collated data (selected months) using pure Decimal summation
    if selected_months:
        if not os.path.exists(COLLATED_CSV):
            raise FileNotFoundError(f"Collated timesheet data not found: {COLLATED_CSV}")
        df = pd.read_csv(COLLATED_CSV, low_memory=False)
        df["dt"] = pd.to_datetime(df["Start Date"], format="%d/%m/%Y", errors="coerce")
        df["ym"] = df["dt"].dt.to_period("M").astype(str)
        df = df[df["ym"].isin(selected_months)].copy()

        dec_groups: dict[tuple[str, str, str], Decimal] = {}
        for _, r in df.iterrows():
            raw_val = r.get("Billable Amount")
            if pd.isna(raw_val) or _clean_str(raw_val) == "":
                skipped_rows["invalid_rows"] += 1
                continue
            try:
                amt_d = _q2(raw_val)
            except Exception:
                skipped_rows["invalid_rows"] += 1
                continue
            if amt_d == Decimal("0.00"):
                skipped_rows["zero_rows"] += 1
                continue
            if amt_d < Decimal("0.00"):
                skipped_rows["negative_rows"] += 1
                continue
            key = (str(r["ym"]), _clean_str(r.get("Project")), _clean_str(r.get("User")))
            dec_groups[key] = dec_groups.get(key, Decimal("0.00")) + amt_d

        for (ym, proj_clean, user_clean), amt_d in sorted(dec_groups.items()):
            lf, _ = _match_project_ledger(proj_clean, clk_store)
            lt, _ = _match_user_ledger(user_clean, clk_store)
            clockify_entries.append({
                "date": _month_end_str(ym),
                "description": f"Time report: {proj_clean} - User: {user_clean}",
                "debit": float(amt_d),
                "credit": float(amt_d),
                "ledger_from": lf,
                "ledger_to": lt,
            })

    # 2. From uploaded files (Clockify CSV or Bank/CC statements)
    if uploaded_files:
        # Smart duplicate-format prioritization (matches Tallyimport/app.py)
        lower_names = [fn.lower() for fn, _ in uploaded_files if fn]
        has_hdfc_xls = any("hdfc" in n and (n.endswith(".xls") or n.endswith(".xlsx")) for n in lower_names)
        has_kotak_csv = any("kotak" in n and n.endswith(".csv") for n in lower_names)

        tally_app = _try_import_tallyimport_app()
        if tally_app is not None:
            tally_app.PAYMENT_LEDGERS = pay_store["ledgers"]
            tally_app.CLOCKIFY_LEDGERS = clk_store["ledgers"]
        for fname, raw in uploaded_files:
            fn_low = fname.lower()
            if "hdfc" in fn_low and fn_low.endswith(".pdf") and has_hdfc_xls:
                skipped_files.append(f"{fname} (skipped: tabular HDFC XLS/XLSX preferred)")
                continue
            if "kotak" in fn_low and fn_low.endswith(".pdf") and has_kotak_csv:
                skipped_files.append(f"{fname} (skipped: tabular Kotak CSV preferred)")
                continue
            if _is_clockify_csv_bytes(raw, fname):
                parsed_clk, sk = _parse_clockify_csv_bytes(raw, fname, clk_store)
                clockify_entries.extend(parsed_clk)
                for k in skipped_rows:
                    skipped_rows[k] += sk[k]
            elif tally_app is not None:
                tmp = os.path.join(tempfile.gettempdir(), f"ti_{uuid.uuid4().hex}_{os.path.basename(fname)}")
                with open(tmp, "wb") as f:
                    f.write(raw)
                try:
                    parsed = []
                    if "hdfc" in fn_low and (fn_low.endswith(".xls") or fn_low.endswith(".xlsx")):
                        parsed = tally_app.parse_earthscapes_hdfc_bank_statement(tmp)
                    elif "hdfc" in fn_low and fn_low.endswith(".pdf"):
                        parsed = tally_app.parse_earthscapes_hdfc_bank_statement_pdf(tmp)
                    elif "kotak" in fn_low and fn_low.endswith(".csv"):
                        parsed = tally_app.parse_earthscapes_kotak_bank_statement(tmp)
                    elif "kotak" in fn_low and fn_low.endswith(".pdf"):
                        parsed = tally_app.parse_earthscapes_kotak_bank_statement_pdf(tmp)
                    elif fn_low.endswith(".pdf"):
                        parsed = tally_app.parse_icici_cc_statement(tmp)
                    bank_entries.extend(parsed)
                finally:
                    if os.path.exists(tmp):
                        os.remove(tmp)
            else:
                raise ValueError(f"Bank/CC parser requires Tallyimport app for '{fname}'.")

    if not clockify_entries and not bank_entries:
        raise ValueError("No valid Clockify or bank/CC transactions found.")

    # Build exact Tallyimport Excel workbook
    wb = Workbook()
    wb.remove(wb.active)
    dup_fill = PatternFill(start_color="FFF2CC", end_color="FFF2CC", fill_type="solid")
    ws_bank = None
    ws_clk = None

    if bank_entries:
        bkeys = [(str(e.get("date", "")).strip(), str(e.get("description", "")).strip(), float(e.get("debit") or 0.0), float(e.get("credit") or 0.0)) for e in bank_entries]
        bcounts = Counter(bkeys)
        ws_bank = wb.create_sheet("Bank_Entries")
        ws_bank.append(["Date", "Description", "Debit", "Credit", "Ledger From (Debit)", "Ledger To (Credit)", "Voucher Type"])
        for idx, e in enumerate(bank_entries):
            is_f = _is_bank_cash_ledger(e["ledger_from"])
            is_t = _is_bank_cash_ledger(e["ledger_to"])
            vch = "Contra" if (is_f and is_t) else ("Payment" if e["debit"] > 0 else "Receipt")
            ws_bank.append([e["date"], e["description"], e["debit"], e["credit"], e["ledger_from"], e["ledger_to"], vch])
            if bcounts[bkeys[idx]] > 1:
                for c in range(1, 8):
                    ws_bank.cell(ws_bank.max_row, c).fill = dup_fill
        ws_rp = wb.create_sheet("_Ledgers_Payment")
        for led in pay_store["ledgers"]:
            ws_rp.append([led])
        mr = len(bank_entries) + 1
        dv = DataValidation(type="list", formula1=f"=_Ledgers_Payment!$A$1:$A${len(pay_store['ledgers'])}", allow_blank=True)
        ws_bank.add_data_validation(dv)
        dv.add(f"E2:E{mr}")
        dv.add(f"F2:F{mr}")
        dv_v = DataValidation(type="list", formula1='"Payment,Receipt,Contra,Journal"', allow_blank=True)
        ws_bank.add_data_validation(dv_v)
        dv_v.add(f"G2:G{mr}")
        ws_rp.sheet_state = "hidden"

    if clockify_entries:
        ckeys = [(str(e["date"]).strip(), str(e["description"]).strip(), float(e["debit"]), float(e["credit"])) for e in clockify_entries]
        ccounts = Counter(ckeys)
        ws_clk = wb.create_sheet("Clockify_Entries")
        ws_clk.append(["Date", "Description", "Debit", "Credit", "Ledger From (Debit)", "Ledger To (Credit)", "Voucher Type"])
        for idx, e in enumerate(clockify_entries):
            row_idx = ws_clk.max_row + 1
            _write_safe_text_cell(ws_clk, row_idx, 1, e["date"])
            _write_safe_text_cell(ws_clk, row_idx, 2, e["description"])
            ws_clk.cell(row=row_idx, column=3, value=e["debit"])
            ws_clk.cell(row=row_idx, column=4, value=e["credit"])
            _write_safe_text_cell(ws_clk, row_idx, 5, e["ledger_from"])
            _write_safe_text_cell(ws_clk, row_idx, 6, e["ledger_to"])
            _write_safe_text_cell(ws_clk, row_idx, 7, "Journal")
            if ccounts[ckeys[idx]] > 1:
                for c in range(1, 8):
                    ws_clk.cell(row_idx, c).fill = dup_fill
        ws_rc = wb.create_sheet("_Ledgers_Clockify")
        for idx_l, led in enumerate(clk_store["ledgers"], start=1):
            _write_safe_text_cell(ws_rc, idx_l, 1, led)
        mr = len(clockify_entries) + 1
        dv = DataValidation(type="list", formula1=f"=_Ledgers_Clockify!$A$1:$A${len(clk_store['ledgers'])}", allow_blank=True)
        ws_clk.add_data_validation(dv)
        dv.add(f"E2:E{mr}")
        dv.add(f"F2:F{mr}")
        dv_v = DataValidation(type="list", formula1='"Payment,Receipt,Contra,Journal"', allow_blank=True)
        ws_clk.add_data_validation(dv_v)
        dv_v.add(f"G2:G{mr}")
        ws_rc.sheet_state = "hidden"

    if ws_bank and ws_clk:
        wb.active = ws_bank
        filename = "Tally_Universal_Import.xlsx"
    elif ws_bank:
        wb.active = ws_bank
        filename = "Tally_Statements_Import.xlsx"
    else:
        wb.active = ws_clk
        filename = "Tally_Clockify_Import.xlsx"

    fd_x, tmp_xlsx = tempfile.mkstemp(prefix=".ti_xlsx_", suffix=".xlsx", dir=EXPORTS_DIR)
    os.close(fd_x)
    try:
        wb.save(tmp_xlsx)
        os.replace(tmp_xlsx, LATEST_REVIEW_XLSX)
    finally:
        if os.path.exists(tmp_xlsx):
            os.remove(tmp_xlsx)
    with open(LATEST_REVIEW_XLSX, "rb") as f:
        check = check_excel_bytes(f.read(), filename)
    return {
        "filename": filename,
        "skipped_files": skipped_files,
        "skipped_rows": skipped_rows,
        "check": check,
    }


# ---------------------------------------------------------------------------
# Stage 2: Check Excel & Export Verified Tally UTF-16 LE XML
# ---------------------------------------------------------------------------

def _find_sheet(sheet_names: list[str], candidates: list[str]) -> str | None:
    for c in candidates:
        for s in sheet_names:
            if s.strip().lower() == c.strip().lower():
                return s
    return None


def _format_tally_date(date_val: Any) -> str:
    """Parse a valid date cell strictly to YYYYMMDD; return '' for non-dates (never invent fake dates)."""
    if date_val is None or (isinstance(date_val, float) and pd.isna(date_val)):
        return ""
    if isinstance(date_val, (datetime.date, datetime.datetime)):
        return date_val.strftime("%Y%m%d")
    s = str(date_val).strip()
    if not s or s.lower() in ("nan", "nat", "total", "grand total", "subtotal", "sub total"):
        return ""
    try:
        dt = pd.to_datetime(s, dayfirst=True, errors="raise")
        return dt.strftime("%Y%m%d")
    except Exception:
        digits = re.sub(r"\D", "", s)
        if len(digits) == 8 and digits[:2] in ("19", "20"):
            try:
                datetime.datetime.strptime(digits, "%Y%m%d")
                return digits
            except ValueError:
                return ""
        return ""


def check_excel_bytes(raw: bytes, filename: str = "review.xlsx") -> dict[str, Any]:
    """Pre-flight check of a Tallyimport Excel file before XML generation."""
    _check_xlsx_zip_bomb(raw, filename)
    clk_store = load_ledger_store("clockify")
    pay_store = load_ledger_store("payment")
    clk_set = set(clk_store["ledgers"])
    pay_set = set(pay_store["ledgers"])

    xl = pd.ExcelFile(io.BytesIO(raw))
    stmt_sheet = _find_sheet(xl.sheet_names, ["Bank_Entries", "Statement_Entries", "Statements", "Bank", "Bank Entries"])
    clk_sheet = _find_sheet(xl.sheet_names, ["Clockify_Entries", "Clockify", "Timesheet_Entries", "Timesheet", "Clockify Entries"])

    result: dict[str, Any] = {
        "filename": os.path.basename(str(filename).replace("\\", "/")),
        "sheets": xl.sheet_names,
        "has_bank": bool(stmt_sheet),
        "has_clockify": bool(clk_sheet),
        "clockify_rows": 0,
        "bank_rows": 0,
        "clockify_debit": 0.0,
        "clockify_credit": 0.0,
        "bank_debit": 0.0,
        "bank_credit": 0.0,
        "total_debit": 0.0,
        "total_credit": 0.0,
        "imbalance": 0.0,
        "suspense_count": 0,
        "suspense_amount": 0.0,
        "suspense_items": [],
        "unknown_ledgers": [],
        "formula_warnings": [],
        "duplicate_count": 0,
        "months": [],
        "ready_for_xml": False,
    }

    # Scan raw cell formulas (data_only=False) so pandas' data_only=True read never hides live formulas (CWE-1236)
    if zipfile.is_zipfile(io.BytesIO(raw)):
        from openpyxl import load_workbook as _load_wb
        raw_wb = _load_wb(io.BytesIO(raw), data_only=False, read_only=True)
        try:
            for sname in raw_wb.sheetnames:
                if sname.startswith("_"):
                    continue
                rws = raw_wb[sname]
                for r_idx, row_vals in enumerate(rws.iter_rows(values_only=True), start=1):
                    for c_idx, cell_val in enumerate(row_vals, start=1):
                        if isinstance(cell_val, str) and _starts_like_formula(cell_val):
                            if len(result["formula_warnings"]) < 50:
                                result["formula_warnings"].append(f"{sname}!R{r_idx}C{c_idx}: {cell_val[:60]}")
        finally:
            raw_wb.close()

    clk_dr_dec = Decimal("0.00")
    clk_cr_dec = Decimal("0.00")
    bnk_dr_dec = Decimal("0.00")
    bnk_cr_dec = Decimal("0.00")
    susp_dec = Decimal("0.00")
    months_set: set[str] = set()
    unknown_set: set[str] = set()
    susp_items: list[dict[str, Any]] = []

    if clk_sheet:
        df = xl.parse(clk_sheet)
        keys = []
        for _, r in df.iterrows():
            dv = r.get("Date")
            if pd.isna(dv):
                continue
            tdate = _format_tally_date(dv)
            if not tdate:
                continue
            dr_d = _q2(r.get("Debit") or 0) if pd.notna(r.get("Debit")) else Decimal("0.00")
            cr_d = _q2(r.get("Credit") or 0) if pd.notna(r.get("Credit")) else Decimal("0.00")
            if dr_d <= 0 and cr_d <= 0:
                continue
            lf = _clean_str(r.get("Ledger From (Debit)")) or "Suspense A/c"
            lt = _clean_str(r.get("Ledger To (Credit)")) or "Suspense A/c"
            desc = _clean_str(r.get("Description"))
            for field_label, fval in (("Description", desc), ("Ledger From", lf), ("Ledger To", lt)):
                if _starts_like_formula(fval) and len(result["formula_warnings"]) < 50:
                    result["formula_warnings"].append(f"{clk_sheet} {field_label}: {fval[:60]}")
            months_set.add(f"{tdate[:4]}-{tdate[4:6]}")
            result["clockify_rows"] += 1
            clk_dr_dec += dr_d
            clk_cr_dec += cr_d
            if lf not in clk_set:
                unknown_set.add(lf)
            if lt not in clk_set:
                unknown_set.add(lt)
            if lf == "Suspense A/c" or lt == "Suspense A/c":
                result["suspense_count"] += 1
                susp_dec += max(dr_d, cr_d)
                if len(susp_items) < 200:
                    susp_items.append({
                        "sheet": clk_sheet,
                        "date": str(dv),
                        "description": desc,
                        "amount": float(max(dr_d, cr_d)),
                        "ledger_from": lf,
                        "ledger_to": lt,
                    })
            keys.append((tdate, desc, str(dr_d), str(cr_d)))
        result["duplicate_count"] += sum(v - 1 for v in Counter(keys).values() if v > 1)

    if stmt_sheet:
        df = xl.parse(stmt_sheet)
        keys = []
        for _, r in df.iterrows():
            dv = r.get("Date")
            if pd.isna(dv):
                continue
            tdate = _format_tally_date(dv)
            if not tdate:
                continue
            dr_d = _q2(r.get("Debit") or 0) if pd.notna(r.get("Debit")) else Decimal("0.00")
            cr_d = _q2(r.get("Credit") or 0) if pd.notna(r.get("Credit")) else Decimal("0.00")
            if dr_d <= 0 and cr_d <= 0:
                continue
            lf = _clean_str(r.get("Ledger From (Debit)")) or "Suspense A/c"
            lt = _clean_str(r.get("Ledger To (Credit)")) or "Suspense A/c"
            desc = _clean_str(r.get("Description"))
            for field_label, fval in (("Description", desc), ("Ledger From", lf), ("Ledger To", lt)):
                if _starts_like_formula(fval) and len(result["formula_warnings"]) < 50:
                    result["formula_warnings"].append(f"{stmt_sheet} {field_label}: {fval[:60]}")
            months_set.add(f"{tdate[:4]}-{tdate[4:6]}")
            result["bank_rows"] += 1
            bnk_dr_dec += dr_d
            bnk_cr_dec += cr_d
            if lf not in pay_set:
                unknown_set.add(lf)
            if lt not in pay_set:
                unknown_set.add(lt)
            if lf == "Suspense A/c" or lt == "Suspense A/c":
                result["suspense_count"] += 1
                susp_dec += max(dr_d, cr_d)
                if len(susp_items) < 200:
                    susp_items.append({
                        "sheet": stmt_sheet,
                        "date": str(dv),
                        "description": desc,
                        "amount": float(max(dr_d, cr_d)),
                        "ledger_from": lf,
                        "ledger_to": lt,
                    })
            keys.append((tdate, desc, str(dr_d), str(cr_d)))
        result["duplicate_count"] += sum(v - 1 for v in Counter(keys).values() if v > 1)

    result["clockify_debit"] = float(clk_dr_dec)
    result["clockify_credit"] = float(clk_cr_dec)
    result["bank_debit"] = float(bnk_dr_dec)
    result["bank_credit"] = float(bnk_cr_dec)
    # Note: Bank_Entries rows are single-sided (Payment OR Receipt); Tally generates the offsetting leg automatically.
    # Therefore total_debit/total_credit/imbalance measure Journal (Clockify) double-entry balance directly.
    result["total_debit"] = float(clk_dr_dec if clk_sheet else bnk_dr_dec)
    result["total_credit"] = float(clk_cr_dec if clk_sheet else bnk_cr_dec)
    result["imbalance"] = float(clk_dr_dec - clk_cr_dec) if clk_sheet else 0.0
    result["suspense_amount"] = float(susp_dec)
    result["suspense_items"] = susp_items
    result["unknown_ledgers"] = sorted(unknown_set)
    result["months"] = sorted(months_set)
    result["ready_for_xml"] = (result["clockify_rows"] + result["bank_rows"]) > 0
    return result


def _deterministic_guid(company_name: str, vch: dict[str, Any], key_hint: str = "") -> str:
    """Produce a stable RFC-4122 UUID5 so re-importing the same voucher avoids double-booking."""
    base = f"{company_name}|{vch['date']}|{vch['vch_type']}|{key_hint}"
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, base))


def generate_tally_xml(vouchers: list[dict[str, Any]], company_name: str = "") -> str:
    company_name = _clean_str(company_name) or os.environ.get("TALLY_COMPANY_NAME", "Terranix Import")
    lines = [
        "<ENVELOPE>",
        " <HEADER>",
        "  <TALLYREQUEST>Import Data</TALLYREQUEST>",
        " </HEADER>",
        " <BODY>",
        "  <IMPORTDATA>",
        "   <REQUESTDESC>",
        "    <REPORTNAME>All Masters</REPORTNAME>",
        "    <STATICVARIABLES>",
        f"     <SVCURRENTCOMPANY>{_xml_safe(company_name)}</SVCURRENTCOMPANY>",
        "    </STATICVARIABLES>",
        "   </REQUESTDESC>",
        "   <REQUESTDATA>",
    ]
    seen_keys: dict[str, int] = {}
    for vch in vouchers:
        # Build stable identity key for Journal vs Bank/CC vouchers
        if vch["vch_type"] == "Journal":
            cr_names = sorted(e["name"] for e in vch["ledger_entries"] if e["is_deemed_positive"] == "No")
            base_hint = "|".join(cr_names) if cr_names else vch.get("narration", "")
        else:
            legs = "|".join(f"{e['name']}:{e['amount']:.2f}" for e in vch["ledger_entries"])
            base_hint = f"{legs}|{vch.get('narration', '')}"
        occ = seen_keys.get(base_hint + "|" + vch["date"] + "|" + vch["vch_type"], 0)
        seen_keys[base_hint + "|" + vch["date"] + "|" + vch["vch_type"]] = occ + 1
        key_hint = base_hint if occ == 0 else f"{base_hint}#{occ}"
        guid = _deterministic_guid(company_name, vch, key_hint)
        lines += [
            '    <TALLYMESSAGE xmlns:UDF="TallyUDF">',
            f'     <VOUCHER REMOTEID="{guid}" VCHTYPE="{vch["vch_type"]}" ACTION="Create">',
            f'      <DATE>{vch["date"]}</DATE>',
            f"      <GUID>{guid}</GUID>",
            f'      <NARRATION>{_xml_safe(vch["narration"])}</NARRATION>',
            f'      <VOUCHERTYPENAME>{vch["vch_type"]}</VOUCHERTYPENAME>',
            "      <VOUCHERNUMBER></VOUCHERNUMBER>",
        ]
        if vch["vch_type"] != "Journal":
            lines.append(f'      <PARTYLEDGERNAME>{xml_escape(vch["party_ledger"])}</PARTYLEDGERNAME>')
        lines += [
            "      <CSTFORMISSUETYPE/>",
            "      <CSTFORMRECVTYPE/>",
            "      <FBTPAYMENTTYPE>Default</FBTPAYMENTTYPE>",
        ]
        if vch["vch_type"] == "Journal":
            lines.append("      <VCHGSTCLASS/>")
        lines += [
            "      <DIFFACTUALQTY>No</DIFFACTUALQTY>",
            "      <AUDITED>No</AUDITED>",
            "      <FORJOBCOSTING>No</FORJOBCOSTING>",
            "      <ISOPTIONAL>No</ISOPTIONAL>",
            f'      <EFFECTIVEDATE>{vch["date"]}</EFFECTIVEDATE>',
            "      <USEFORINTEREST>No</USEFORINTEREST>",
            "      <USEFORGAINLOSS>No</USEFORGAINLOSS>",
            "      <USEFORGODOWNTRANSFER>No</USEFORGODOWNTRANSFER>",
            "      <USEFORCOMPOUND>No</USEFORCOMPOUND>",
            "      <EXCISEOPENING>No</EXCISEOPENING>",
            "      <USEFORFINALPRODUCTION>No</USEFORFINALPRODUCTION>",
            "      <ISCANCELLED>No</ISCANCELLED>",
            f'      <HASCASHFLOW>{vch["has_cash_flow"]}</HASCASHFLOW>',
            "      <ISPOSTDATED>No</ISPOSTDATED>",
            "      <USETRACKINGNUMBER>No</USETRACKINGNUMBER>",
            "      <ISINVOICE>No</ISINVOICE>",
            "      <MFGJOURNAL>No</MFGJOURNAL>",
            "      <HASDISCOUNTS>No</HASDISCOUNTS>",
            "      <ASPAYSLIP>No</ASPAYSLIP>",
            "      <ISCOSTCENTRE>No</ISCOSTCENTRE>",
            "      <ISDELETED>No</ISDELETED>",
            "      <ASORIGINAL>No</ASORIGINAL>",
        ]
        for entry in vch["ledger_entries"]:
            lines += [
                "      <ALLLEDGERENTRIES.LIST>",
                f'       <LEDGERNAME>{_xml_safe(entry["name"])}</LEDGERNAME>',
                "       <GSTCLASS/>",
                f'       <ISDEEMEDPOSITIVE>{entry["is_deemed_positive"]}</ISDEEMEDPOSITIVE>',
                "       <LEDGERFROMITEM>No</LEDGERFROMITEM>",
                "       <REMOVEZEROENTRIES>No</REMOVEZEROENTRIES>",
                f'       <ISPARTYLEDGER>{entry["is_party"]}</ISPARTYLEDGER>',
                f'       <AMOUNT>{entry["amount"]:.2f}</AMOUNT>',
                "      </ALLLEDGERENTRIES.LIST>",
            ]
        lines += ["     </VOUCHER>", "    </TALLYMESSAGE>"]
    lines += ["   </REQUESTDATA>", "  </IMPORTDATA>", " </BODY>", "</ENVELOPE>"]
    return "\r\n".join(lines)


def _encode_and_verify_xml(vouchers: list[dict[str, Any]], company_name: str = "") -> bytes:
    xml_str = generate_tally_xml(vouchers, company_name=company_name)
    root = _safe_xml_fromstring(xml_str)
    amts = [Decimal(el.text) for el in root.findall(".//ALLLEDGERENTRIES.LIST/AMOUNT")]
    net = sum(amts, Decimal("0.00"))
    if net != Decimal("0.00"):
        raise ValueError(f"XML balance verification failed: net amount = {net}")
    return codecs.BOM_UTF16_LE + xml_str.encode("utf-16le")


def export_xml_from_excel(
    raw: bytes,
    split_by_month: bool = False,
    company_name: str = "",
    allow_issues: bool = True,
) -> tuple[bytes, str, str]:
    """Convert reviewed Excel into verified UTF-16 LE BOM Tally XML (or ZIP if multiple/split).

    When `allow_issues=False` (used by the UI's fail-closed default), blocks export if
    there are unknown ledgers, Suspense A/c rows, or Journal imbalances.
    """
    if not allow_issues:
        chk = check_excel_bytes(raw, "upload.xlsx")
        reasons = []
        if chk["imbalance"] != 0.0:
            reasons.append(f"Journal imbalance of {chk['imbalance']:.2f}")
        if chk["unknown_ledgers"]:
            sample = ", ".join(chk["unknown_ledgers"][:5])
            reasons.append(f"{len(chk['unknown_ledgers'])} unknown ledger(s): {sample}")
        if chk["suspense_count"] > 0:
            reasons.append(f"{chk['suspense_count']} Suspense A/c row(s) (INR {chk['suspense_amount']:,.2f})")
        if reasons:
            raise ValueError("Export blocked by safety check: " + "; ".join(reasons) + ". Fix in Excel or explicitly allow issues.")

    xl = pd.ExcelFile(io.BytesIO(raw))
    stmt_sheet = _find_sheet(xl.sheet_names, ["Bank_Entries", "Statement_Entries", "Statements", "Bank", "Bank Entries"])
    clk_sheet = _find_sheet(xl.sheet_names, ["Clockify_Entries", "Clockify", "Timesheet_Entries", "Timesheet", "Clockify Entries"])

    statement_vouchers: list[dict[str, Any]] = []
    clockify_vouchers: list[dict[str, Any]] = []

    if stmt_sheet:
        df_b = xl.parse(stmt_sheet)
        for _, r in df_b.iterrows():
            dv = r.get("Date")
            if pd.isna(dv):
                continue
            tdate = _format_tally_date(dv)
            if not tdate:
                continue
            dr_d = _q2(r.get("Debit") or 0) if pd.notna(r.get("Debit")) else Decimal("0.00")
            cr_d = _q2(r.get("Credit") or 0) if pd.notna(r.get("Credit")) else Decimal("0.00")
            amt_d = dr_d if dr_d > 0 else cr_d
            if amt_d <= 0:
                continue
            lf = _clean_str(r.get("Ledger From (Debit)")) or "Suspense A/c"
            lt = _clean_str(r.get("Ledger To (Credit)")) or "Suspense A/c"
            is_f = _is_bank_cash_ledger(lf)
            is_t = _is_bank_cash_ledger(lt)
            vt_raw = _clean_str(r.get("Voucher Type"))
            vch = vt_raw if vt_raw else ("Contra" if (is_f and is_t) else ("Payment" if dr_d > 0 else "Receipt"))
            party = lt if vch == "Payment" else (lf if vch in ("Receipt", "Contra") else lt)
            statement_vouchers.append({
                "vch_type": vch,
                "date": tdate,
                "narration": _clean_str(r.get("Description")),
                "party_ledger": party,
                "ledger_entries": [
                    {"name": lf, "amount": -amt_d, "is_deemed_positive": "Yes", "is_party": "Yes" if (is_f and vch in ("Payment", "Receipt", "Contra")) else "No"},
                    {"name": lt, "amount": amt_d, "is_deemed_positive": "No", "is_party": "Yes" if (is_t and vch in ("Payment", "Receipt", "Contra")) else "No"},
                ],
                "has_cash_flow": "Yes" if vch in ("Payment", "Receipt", "Contra") else "No",
            })

    if clk_sheet:
        df_c = xl.parse(clk_sheet)
        grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        for _, r in df_c.iterrows():
            dv = r.get("Date")
            if pd.isna(dv):
                continue
            tdate = _format_tally_date(dv)
            if not tdate:
                continue
            dr_d = _q2(r.get("Debit") or 0) if pd.notna(r.get("Debit")) else Decimal("0.00")
            cr_d = _q2(r.get("Credit") or 0) if pd.notna(r.get("Credit")) else Decimal("0.00")
            amt_d = dr_d if dr_d > 0 else cr_d
            if amt_d <= 0:
                continue
            lf = _clean_str(r.get("Ledger From (Debit)")) or "Suspense A/c"
            lt = _clean_str(r.get("Ledger To (Credit)")) or "Suspense A/c"
            vch = _clean_str(r.get("Voucher Type")) or "Journal"
            grouped.setdefault((tdate, lt, vch), []).append({
                "lf": lf, "amt": amt_d, "desc": _clean_str(r.get("Description"))
            })
        for (tdate, lt, vch), items in sorted(grouped.items()):
            # Sum exact Decimal paise so Credit ALWAYS equals the exact sum of Debit lines
            psums: dict[str, Decimal] = {}
            custom_desc = None
            for it in items:
                psums[it["lf"]] = psums.get(it["lf"], Decimal("0.00")) + it["amt"]
                if not custom_desc and it["desc"] and not it["desc"].startswith("Time report:"):
                    custom_desc = it["desc"]
            total_d = sum(psums.values(), Decimal("0.00"))
            if custom_desc:
                narr = custom_desc
            else:
                try:
                    dt = datetime.datetime.strptime(tdate, "%Y%m%d")
                    narr = f"Salary - {dt.strftime('%b %y')}"
                except Exception:
                    narr = "Salary Allocation"
            is_to_bc = _is_bank_cash_ledger(lt)
            entries = [
                {
                    "name": lf,
                    "amount": -a,
                    "is_deemed_positive": "Yes",
                    "is_party": "Yes" if (_is_bank_cash_ledger(lf) and vch in ("Payment", "Receipt", "Contra")) else "No",
                }
                for lf, a in psums.items()
            ]
            entries.append({
                "name": lt,
                "amount": total_d,
                "is_deemed_positive": "No",
                "is_party": "Yes" if (is_to_bc and vch in ("Payment", "Receipt", "Contra")) else "No",
            })
            clockify_vouchers.append({
                "vch_type": vch,
                "date": tdate,
                "narration": narr,
                "party_ledger": "" if vch == "Journal" else lt,
                "ledger_entries": entries,
                "has_cash_flow": "Yes" if vch in ("Payment", "Receipt", "Contra") else "No",
            })

    if not statement_vouchers and not clockify_vouchers:
        raise ValueError("No valid vouchers found in the uploaded Excel file.")

    # Split-by-month ZIP mode
    if split_by_month:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            if clockify_vouchers:
                by_m: dict[str, list[dict[str, Any]]] = {}
                for v in clockify_vouchers:
                    by_m.setdefault(v["date"][:6], []).append(v)
                for ym, vlist in sorted(by_m.items()):
                    zf.writestr(f"Tally_Clockify_{ym[:4]}-{ym[4:]}.xml", _encode_and_verify_xml(vlist, company_name=company_name))
            if statement_vouchers:
                by_m = {}
                for v in statement_vouchers:
                    by_m.setdefault(v["date"][:6], []).append(v)
                for ym, vlist in sorted(by_m.items()):
                    zf.writestr(f"Tally_Statements_{ym[:4]}-{ym[4:]}.xml", _encode_and_verify_xml(vlist, company_name=company_name))
        return buf.getvalue(), "Tally_Import_By_Month.zip", "application/zip"

    # Standard Tallyimport output
    if statement_vouchers and not clockify_vouchers:
        return _encode_and_verify_xml(statement_vouchers, company_name=company_name), "Tally_Statements_Import.xml", "application/xml"
    if clockify_vouchers and not statement_vouchers:
        return _encode_and_verify_xml(clockify_vouchers, company_name=company_name), "Tally_Clockify_Import.xml", "application/xml"

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Tally_Statements_Import.xml", _encode_and_verify_xml(statement_vouchers, company_name=company_name))
        zf.writestr("Tally_Clockify_Import.xml", _encode_and_verify_xml(clockify_vouchers, company_name=company_name))
    return buf.getvalue(), "Tally_Import_XMLs.zip", "application/zip"
