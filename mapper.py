"""
CHEF_COMPLAN mapper — comPlan Pensionskasse

Responsibility: EXTRACT + TRANSFORM.
  Opens the annual report PDF (pdfplumber), extracts from the
  "Darstellung der Vermögensanlage nach Anlagekategorien" table (page ~24):
    - Total assets (Strategische Vermögensaufteilung, in Mio. CHF)
    - Zielwerte %  → TARGETALLOCATION series
    - Stand per 31.12.YYYY % → ACTUALALLOCATION series (current & previous year)

Raw PDF layout (German, ~36 pages):
  Table columns per row:
    [label] Strategie% Zielwerte% [Min%] [Max%] Amount_cur %_cur Amount_prev %_prev
  Parent rows (Nominalwerte / Aktien / Realwerte) have no Min/Max columns.
  Amounts use space as thousands separator: "13 430" → 13430
  Percentages use comma decimal: "36,0%" → 36.0
  "–%" means no minimum — parsed as None.
  Footnote markers (single-digit integers) appear between values; filtered by value < 10.
  "P rivate", "G old", "8 ,0%" are pdfplumber spacing artifacts — pre-cleaned.
  extract_text() silently drops styled rows (Anleihen EM, Private Debt, Private Markets,
  Gold); extract_words() is used for line reconstruction to capture all rows.
  "Total Aktiven" label splits across two lines; data is on the following line
  which starts with "Strategische Verm".
  Previous-year rows are MERGED into existing seed data (not overwritten) so
  target allocations from the prior year's report are preserved.

Output: 2 header rows (codes, descriptions) + one data row per year, sorted ascending.
39 series → loaded from headers.json
"""

import json
import logging
import os
import re
from datetime import datetime

import pandas as pd
import pdfplumber

if hasattr(__import__("sys").stdout, "reconfigure"):
    __import__("sys").stdout.reconfigure(encoding="utf-8", errors="replace")

with open(os.path.join(os.path.dirname(__file__), "headers.json"), encoding="utf-8") as _f:
    COLUMN_HEADERS = json.load(_f)

# Derive TOTAL code and which codes have no target allocation, from headers.json
_TOTAL_CODE = next((c for c in COLUMN_HEADERS["codes"] if c and "LEVEL" in c), None)
_ACTUAL_CODES = {c for c in COLUMN_HEADERS["codes"] if c and "ACTUALALLOCATION" in c}
_TARGET_CODES = {c for c in COLUMN_HEADERS["codes"] if c and "TARGETALLOCATION" in c}
_NO_TARGET_CLASSES = {
    c.split(".")[1] for c in _ACTUAL_CODES
    if c.replace("ACTUALALLOCATION", "TARGETALLOCATION") not in _TARGET_CODES
}


# ── German label → asset class code ──────────────────────────────────────────

def _match_label(line: str):
    s = line.lower()
    if "liquidit" in s:                                    return "CASH"
    if "staatsanleihen schweiz" in s:                      return "DOMESTICGOVERNMENTBONDS"
    if "unternehmensanleihen schweiz" in s:                return "DOMESTICCORPORATEBONDS"
    if "staatsanleihen welt" in s:                         return "DEVELOPEDGOVERNMENTBONDS"
    if "unternehmensanleihen welt" in s:                   return "DEVELOPEDCORPORATEBONDS"
    if "anleihen welt em" in s:                            return "EMBONDS"
    if "rivate debt" in s or "darlehen" in s:              return "PRIVATEDEBT"
    if "nominalwerte" in s:                                return None   # no code in reference
    if "aktien schweiz" in s:                              return "DOMESTICEQUITIES"
    if "aktien welt" in s:                                 return "FOREIGNEQUITIES"
    if "rivate mark" in s:                                 return "PRIVATEEQUITY"
    if "aktien" in s:                                      return "EQUITIES"   # parent row
    if "immobilien schweiz" in s:                          return "DOMESTICREALESTATE"
    if "immobilien welt" in s:                             return "FOREIGNREALESTATE"
    if "realwerte" in s:                                   return "REALESTATE"  # parent row
    if "gold" in s or re.search(r"\bg\s+old\b", s):       return "GOLD"
    return None


def _clean_line(line: str) -> str:
    """Fix pdfplumber spacing artifacts inside percentage tokens."""
    # "4,0 %" → "4,0%"   and   "8 ,0%" → "8,0%"
    line = re.sub(r"(\d)\s*,\s*(\d+)\s*%", r"\1,\2%", line)
    return line


def _parse_pct(tok: str):
    tok = tok.strip()
    if tok in ("–%", "–", "-", "-%"):
        return None
    try:
        return float(tok.replace("%", "").replace(",", ".").strip())
    except ValueError:
        return None


def _extract_pcts(line: str) -> list:
    """Return all percentage values from the line in order."""
    cleaned = _clean_line(line)
    tokens = re.findall(r"\d+,\d+%|[–\-]%", cleaned)
    return [_parse_pct(t) for t in tokens]


def _extract_amounts(line: str) -> list:
    """
    Return integer amounts ≥ 10 from the line (filters footnote markers).
    Handles space-as-thousands-separator: "13 430" → 13430.
    Token-based to avoid greedy regex merging separate amounts.
    """
    cleaned = _clean_line(line)
    cleaned = re.sub(r"\d+,\d+%|[–\-]%", " ", cleaned)
    tokens = cleaned.split()
    result = []
    i = 0
    while i < len(tokens):
        if re.match(r"^\d+$", tokens[i]):
            num_str = tokens[i]
            # Absorb following 3-digit groups (thousands separator)
            while i + 1 < len(tokens) and re.match(r"^\d{3}$", tokens[i + 1]):
                i += 1
                num_str += tokens[i]
            val = int(num_str)
            if val >= 10:
                result.append(val)
        i += 1
    return result


# ── PDF extraction ────────────────────────────────────────────────────────────

def _words_to_lines(page) -> list:
    """
    Reconstruct text lines from word bounding boxes.
    extract_text() silently drops rows with coloured backgrounds;
    extract_words() captures them all.
    """
    words = page.extract_words(x_tolerance=5, y_tolerance=3)
    lines_dict = {}
    for w in words:
        y = round(w["top"], 0)
        lines_dict.setdefault(y, []).append(w["text"])
    return [" ".join(ws) for _, ws in sorted(lines_dict.items())]


def _extract_table(pdf) -> tuple:
    """
    Find the allocation table page and return (year_cur, year_prev, rows, totals).
    rows   = {asset_code: [zielwert, actual_cur, actual_prev]}
    totals = {str(year): float (Mio. CHF)}
    """
    for page in pdf.pages:
        text = page.extract_text() or ""
        if "Darstellung der Verm" not in text or "Zielwert" not in text:
            continue
        # Use extract_words for line reconstruction — captures styled rows
        # that extract_text() silently drops.
        lines = _words_to_lines(page)
        return _parse_table_lines(lines)
    logging.warning("[mapper] Allocation table page not found")
    return None, None, {}, {}


def _parse_table_lines(lines: list) -> tuple:

    # Detect years from the header line "31.12.YYYY"
    year_cur = year_prev = None
    for line in lines:
        m = re.findall(r"31[.\s]*12[.\s]*(\d{4})", line)
        if len(m) >= 2:
            year_cur, year_prev = int(m[0]), int(m[1])
            break

    if year_cur is None:
        logging.warning("[mapper] Year header not found in allocation table")
        return None, None, {}, {}

    rows = {}
    totals = {}
    pending_total = False

    for line in lines:
        line = line.strip()
        if not line:
            continue

        # Detect "Total Aktiven" split — next matching line has the data
        if "total aktiven" in line.lower() and not re.search(r"\d+,\d+%", line):
            pending_total = True
            continue

        # Total data line: "Strategische Verm...aufteilung 100,0% 100,0% 13 430 100,0% 12 865 100,0%"
        if pending_total and "strategische verm" in line.lower():
            amounts = _extract_amounts(line)
            if len(amounts) >= 2:
                totals[str(year_cur)] = float(amounts[0])
                totals[str(year_prev)] = float(amounts[1])
            pending_total = False
            continue

        code = _match_label(line)
        if code is None:
            continue

        pcts = _extract_pcts(line)
        # Need at least 4 % values: strat, ziel, ..., %_cur, %_prev
        if len(pcts) < 4:
            continue

        zielwert = pcts[1]       # Zielwerte column
        actual_cur = pcts[-2]    # % at current year (second-to-last)
        actual_prev = pcts[-1]   # % at previous year (last)

        rows[code] = [zielwert, actual_cur, actual_prev]

    return year_cur, year_prev, rows, totals


# ── Mapping to RMP codes ──────────────────────────────────────────────────────

def _build_period_data(year_cur: int, year_prev: int, rows: dict, totals: dict) -> dict:
    """
    Return {period_str: {rmp_code: value}} for both years.
    Current year gets actual + target; previous year gets actual only.
    """
    periods = {}

    for yr, val_idx, include_target in [
        (year_cur,  1, True),
        (year_prev, 2, False),
    ]:
        period = str(yr)
        data = {}

        if _TOTAL_CODE and period in totals:
            data[_TOTAL_CODE] = totals[period]

        for code, vals in rows.items():
            actual_code = f"COMPLAN.{code}.ACTUALALLOCATION.NONE.A.1@COMPLAN"
            target_code = f"COMPLAN.{code}.TARGETALLOCATION.NONE.A.1@COMPLAN"

            if val_idx < len(vals) and vals[val_idx] is not None:
                data[actual_code] = vals[val_idx]

            if include_target and code not in _NO_TARGET_CLASSES:
                if vals[0] is not None:
                    data[target_code] = vals[0]

        periods[period] = data

    return periods


# ── Output row assembly ───────────────────────────────────────────────────────

def _record_to_row(period: str, data: dict) -> list:
    codes = COLUMN_HEADERS["codes"]
    row = [period] + [None] * (len(codes) - 1)
    for i, code in enumerate(codes[1:], start=1):
        val = data.get(code)
        if val is not None:
            try:
                row[i] = float(val)
            except (ValueError, TypeError):
                row[i] = val
    return row


# ── Public interface ──────────────────────────────────────────────────────────

def map_to_output(pdf_path: str, existing_path: str = None) -> pd.DataFrame:
    """
    Extract data from the PDF and merge into existing history.

    pdf_path:      path to downloaded COMPLAN annual report PDF
    existing_path: path to existing DATA xlsx (rows 0/1 = headers, row 2+ = data)

    Returns DataFrame with 2 header rows + date-sorted data rows.
    """
    existing_rows: dict = {}
    if existing_path and os.path.exists(existing_path):
        ex = pd.read_excel(existing_path, header=None)
        for _, r in ex.iloc[2:].iterrows():
            period = str(int(r.iloc[0])) if pd.notna(r.iloc[0]) else None
            if period:
                existing_rows[period] = list(r)
        print(f"[mapper] Loaded {len(existing_rows)} existing rows from {existing_path}")

    with pdfplumber.open(pdf_path) as pdf:
        year_cur, year_prev, rows, totals = _extract_table(pdf)

    if year_cur is None:
        year_cur = datetime.utcnow().year
        print(f"[mapper] WARNING: Could not detect year, using {year_cur}")

    print(f"[mapper] Report year: {year_cur} (comparison: {year_prev})")
    print(f"[mapper] Total assets: {totals}")
    print(f"[mapper] Asset classes extracted: {len(rows)}")
    if rows:
        for code, vals in rows.items():
            print(f"  {code}: ziel={vals[0]}, cur={vals[1]}, prev={vals[2]}")

    new_periods = _build_period_data(year_cur, year_prev, rows, totals)

    for period, data in new_periods.items():
        new_row = _record_to_row(period, data)
        if period in existing_rows:
            # Merge: update only cells where new data has a value.
            # Preserves target allocations from prior reports for previous years.
            merged = list(existing_rows[period])
            for i, val in enumerate(new_row):
                if val is not None:
                    merged[i] = val
            existing_rows[period] = merged
        else:
            existing_rows[period] = new_row

    sorted_rows = [existing_rows[d] for d in sorted(existing_rows)]
    all_rows = [COLUMN_HEADERS["codes"], COLUMN_HEADERS["descriptions"]] + sorted_rows
    return pd.DataFrame(all_rows)


def build_metadata_rows() -> list:
    """Return list of metadata dicts for each series — used by main.py for META xlsx."""
    codes = COLUMN_HEADERS["codes"][1:]
    descs = COLUMN_HEADERS["descriptions"][1:]
    rows = []
    for code, desc in zip(codes, descs):
        unit = "CHF Mio." if "LEVEL" in code else "%"
        rows.append({
            "CODE":              code,
            "DESCRIPTION":       desc,
            "FREQUENCY":         "Annual",
            "UNIT":              unit,
            "SOURCE_NAME":       "COMPLAN",
            "SOURCE_URL":        "https://www.pk-complan.ch/fr/publications",
            "DATASET":           "CHEF_COMPLAN",
            "NEXT_RELEASE_DATE": "",
        })
    return rows
