"""Import holdings files a user downloaded in their own browser.

Some providers block automated access (eg bot challenges), so their holdings are
not fetched by this library. Their fund pages still offer a holdings download to
every visitor. import_holdings_file() parses such a file into the common holdings
format (see etf_scraper.holdings), with source "manual_download".

    from etf_scraper import import_holdings_file
    df = import_holdings_file("WisdomTree", "fund-holdings-1000492.csv",
                              fund_isin="IE00...", as_of_date="2026-11-11")

No requests are made. Files often carry neither the fund's identity nor a date, so
pass fund_isin / fund_ticker and as_of_date; without as_of_date the file's
modification date (normally the download day) is used. Files that state the fund
and date themselves (Fidelity) need neither.
"""

import html
import logging
import re
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Dict, Optional, Union

import pandas as pd

from etf_scraper.config import WISDOMTREE_FUNDS_FILE
from etf_scraper.holdings import normalize_holdings
from etf_scraper.parsers import read_table, to_number

logger = logging.getLogger(__name__)

SOURCE_MANUAL = "manual_download"


def _parse_wisdomtree(path: Path) -> pd.DataFrame:
    """WisdomTree "fund-holdings-<id>.csv": Sector, Name, Weight ("5.86%")."""
    df = read_table(path.read_text(encoding="utf-8-sig"))
    missing = {"Name", "Weight"} - set(df.columns)
    if missing:
        raise ValueError(f"Not a WisdomTree holdings file, missing columns {sorted(missing)}")
    df = df.rename(columns={"Sector": "sector", "Name": "name", "Weight": "weight"})
    df["weight"] = to_number(df["weight"]).values
    for col in ["sector", "name"]:
        if col in df:
            text_col = df[col].str.strip()
            df[col] = text_col.where(text_col != "", None)
    return df[df["name"].notna()].reset_index(drop=True)


ISIN_RE = re.compile(r"[A-Z]{2}[A-Z0-9]{9}[0-9]")
FIDELITY_DATE_LABELS = {"datum:", "date:", "datum", "date"}


def _parse_fidelity(path: Path) -> pd.DataFrame:
    """Fidelity "FullFundHoldings_<ISIN>.xlsx" (fund page download, partner.fidelity.de):
    one sheet named after the fund ISIN with the fund name in the first row, a
    "Datum:"/"Date:" row, then ISIN, Name, weight in percent ("Gewichtung (%)").

    The fund's ISIN, name and date go into fund_isin, fund_name and as_of_date.
    """
    sheets = pd.read_excel(path, header=None, sheet_name=None, dtype=object)
    sheet_name, raw = next(iter(sheets.items()))
    cells = raw.apply(lambda col: col.map(lambda v: str(v).strip() if pd.notna(v) else ""))
    header_rows = cells.index[cells.iloc[:, 0].str.upper() == "ISIN"]
    if not len(header_rows) or raw.shape[1] < 3:
        raise ValueError("Not a Fidelity holdings file, no ISIN / Name / weight header")
    header = header_rows[0]
    meta = cells.loc[: header - 1]

    df = raw.loc[header + 1 :, raw.columns[:3]].copy()
    df.columns = ["isin", "name", "weight"]
    df["isin"] = df["isin"].map(lambda v: str(v).strip().upper() if pd.notna(v) else None)
    df["name"] = df["name"].map(lambda v: str(v).strip() if pd.notna(v) else None)
    df["weight"] = to_number(df["weight"]).values
    df = df[df["name"].notna() & (df["name"] != "")].reset_index(drop=True)

    date_row = meta[meta.iloc[:, 0].str.lower().isin(FIDELITY_DATE_LABELS)]
    if len(date_row):
        df["as_of_date"] = pd.to_datetime(date_row.iloc[0, 1], errors="coerce", dayfirst=False)
    if len(meta) and meta.iloc[0, 0] and meta.iloc[0, 0].lower() not in FIDELITY_DATE_LABELS:
        df["fund_name"] = meta.iloc[0, 0]
    fund_isin = ISIN_RE.fullmatch(str(sheet_name).strip().upper()) or ISIN_RE.search(path.name.upper())
    if fund_isin:
        df["fund_isin"] = fund_isin[0]
    return df


PARSERS: Dict[str, Callable[[Path], pd.DataFrame]] = {
    "WisdomTree": _parse_wisdomtree,
    "Fidelity": _parse_fidelity,
}

# ---------------------------------------------------------------- WisdomTree ids

WT_FILE_ID_RE = re.compile(r"fund-holdings-(\d+)")


def load_wisdomtree_funds() -> pd.DataFrame:
    """WisdomTree product numbers (as in "fund-holdings-<number>.csv") with ISIN,
    ticker and name of the share class, from data/wisdomtree_funds.csv."""
    return pd.read_csv(WISDOMTREE_FUNDS_FILE, dtype=str, keep_default_na=False)


def wisdomtree_funds_from_page(page: str) -> pd.DataFrame:
    """Product number, ISIN, ticker and name pairs found in a WisdomTree fund page
    saved in a browser (used by scripts/update_wisdomtree_funds.py).

    Two sources on the page: embedded product data ("productId":"1000492.product",
    "isin":..., "productName":..., "ticker":...), and the page's own share class
    (the header's ticker, name and ISIN, with the product number its download links
    use).
    """
    text = page.replace('\\"', '"')
    rows = {}
    for m in re.finditer(
        r'"productId":"(\d+)\.product","isin":"([A-Z]{2}[A-Z0-9]{9}[0-9])"'
        r'(?:,"[^"]+":"[^"]*")*?,"productName":"([^"]+)","ticker":"([A-Z0-9]+)"',
        text,
    ):
        rows[m[1]] = {"fund_id": m[1], "isin": m[2], "ticker": m[4], "fund_name": m[3]}

    header = re.search(
        r'tabindex="0">([A-Z0-9]{2,8})</span><span class="typ-h3">([^<]+)</span></h1>'
        r'.{0,400}?ISIN: ([A-Z]{2}[A-Z0-9]{9}[0-9])',
        text,
        re.S,
    )
    link_ids = re.findall(r"(\d{6,8})\.product/[^/\"]+/download", text)
    candidates = [i for i in link_ids if i not in rows]
    if header and candidates:
        page_id = max(set(candidates), key=candidates.count)
        rows[page_id] = {
            "fund_id": page_id, "isin": header[3], "ticker": header[1],
            "fund_name": html.unescape(header[2]).strip(),
        }
    return pd.DataFrame(list(rows.values()), columns=["fund_id", "isin", "ticker", "fund_name"])


def import_holdings_file(
    provider: str,
    path: Union[str, Path],
    fund_isin: Optional[str] = None,
    fund_ticker: Optional[str] = None,
    as_of_date: Union[date, str, None] = None,
) -> pd.DataFrame:
    """Parse a holdings file downloaded by hand into the common holdings format.

    Args:
    - provider: one of PARSERS, eg "WisdomTree"
    - path: the downloaded file
    - fund_isin, fund_ticker: the fund the file belongs to (files often omit it)
    - as_of_date: the holdings date; defaults to the date in the file, else the
      file's modification date
    """
    key = next((k for k in PARSERS if k.lower() == provider.lower()), None)
    if key is None:
        raise ValueError(f"No manual import for {provider!r}, available: {', '.join(PARSERS)}")
    path = Path(path).expanduser()
    df = PARSERS[key](path)
    if "fund_isin" in df:
        file_isin = df.pop("fund_isin").iloc[0] if len(df) else None
        if fund_isin and file_isin and fund_isin.upper() != file_isin:
            logger.warning(f"{key}: {path.name} is for {file_isin}, not {fund_isin.upper()}")
        fund_isin = fund_isin or file_isin

    if key == "WisdomTree" and not (fund_isin or fund_ticker):
        m = WT_FILE_ID_RE.search(path.name)
        known = load_wisdomtree_funds()
        match = known[known["fund_id"] == m[1]] if m else known.iloc[0:0]
        if len(match):
            fund_isin, fund_ticker = match.iloc[0]["isin"], match.iloc[0]["ticker"]
            df["fund_name"] = match.iloc[0]["fund_name"]
        else:
            logger.warning(
                f"{key}: unknown fund {path.name}; pass fund_isin, or add it with "
                "scripts/update_wisdomtree_funds.py"
            )

    if as_of_date is not None:
        df["as_of_date"] = pd.Timestamp(as_of_date)
    elif "as_of_date" not in df or df["as_of_date"].isna().all():
        as_of_date = datetime.fromtimestamp(path.stat().st_mtime).date()
        logger.info(f"{key}: no holdings date given, using the file date {as_of_date}")
        df["as_of_date"] = pd.Timestamp(as_of_date)
    return normalize_holdings(
        df,
        fund_ticker=fund_ticker,
        fund_isin=fund_isin.upper() if fund_isin else None,
        provider=key,
        source=SOURCE_MANUAL,
    )
