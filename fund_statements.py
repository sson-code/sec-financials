#!/usr/bin/env python3
"""
fund_statements.py — Mutual fund data from SEC N-CSR / N-CSRS filings.

Uses the OEF (Open-End Fund) taxonomy. OEF filings have a flat fact structure
(not a hierarchical line-item tree like US-GAAP), so data is rendered by
grouping OEF concepts into logical sections and pivoting by share class.

One CIK can contain multiple fund series (e.g., Vanguard 500 Index, Vanguard
Growth Index, etc.).  When the user provides a ticker, we filter to only the
matching series using FundName.

Usage:
  export SEC_USER_AGENT="Your Name you@company.com"
  python fund_statements.py VFINX
"""
from __future__ import annotations

import argparse
import os
import re
from collections import defaultdict

from sec_statements import (
    SEC, Ctx, FactStore,
    locate_files, parse_instance,
)

# Filing form types that carry OEF XBRL data
FUND_FORMS = ("N-CSR", "N-CSRS")
PROSPECTUS_FORMS = ("485BPOS",)

# Concepts whose raw value is a percentage (0.0350 → "3.50%")
_PCT_CONCEPTS = frozenset({
    "ExpenseRatioPct", "InvestmentCompanyPortfolioTurnover",
})

# Concepts whose raw value is a plain count (not dollars)
_COUNT_CONCEPTS = frozenset({"HoldingsCount"})


# ------------------------------------------------------------------- helpers

def _dim_value(ctx: Ctx, axis_local: str) -> str | None:
    """Return the member local name for a given axis, or None."""
    for ax, mem in (ctx.dims or ()):
        if (ax.split(":")[-1] if ":" in ax else ax) == axis_local:
            return mem.split(":")[-1] if ":" in mem else mem
    return None


def _fmt_value(val, local_name: str) -> str:
    """Format a fact value for display."""
    if isinstance(val, float):
        if local_name in _PCT_CONCEPTS:
            return f"{val:.2%}"
        if local_name in _COUNT_CONCEPTS:
            return f"{int(val):,}"
        if abs(val) >= 1_000_000:
            return f"${val:,.0f}"
        if val != int(val):
            return f"${val:,.2f}"
        return f"${int(val):,}"
    return str(val)


# ------------------------------------------------------------------- discovery

def fund_ticker_to_cik(sec: SEC, ticker_or_cik: str) -> tuple[str, str, str | None, str | None]:
    """Resolve a mutual fund ticker or CIK to (cik, name, series_id, class_id).

    - All-digit input → CIK lookup
    - Otherwise → symbol lookup in SEC company_tickers_mf.json
    """
    t = ticker_or_cik.strip()

    # CIK input
    if re.match(r"^\d{1,10}$", t):
        cik = f"{int(t):010d}"
        try:
            sub = sec.json(f"https://data.sec.gov/submissions/CIK{cik}.json")
            name = sub.get("name", f"CIK {cik}")
            return cik, name, None, None
        except Exception:
            raise ValueError(f"CIK {cik} not found in SEC EDGAR")

    # Mutual fund ticker lookup
    data = sec.json("https://www.sec.gov/files/company_tickers_mf.json")
    fields = data["fields"]
    idx = {f: i for i, f in enumerate(fields)}

    tu = t.upper()
    for row in data["data"]:
        if (row[idx["symbol"]] or "").upper() == tu:
            cik = f"{int(row[idx['cik']]):010d}"
            try:
                sub = sec.json(f"https://data.sec.gov/submissions/CIK{cik}.json")
                name = sub.get("name", f"CIK {cik}")
            except Exception:
                name = f"CIK {cik}"
            return cik, name, row[idx["seriesId"]], row[idx["classId"]]

    raise ValueError(
        f"Fund ticker '{ticker_or_cik}' not found in SEC mutual fund ticker file. "
        f"Try fund_search() to search by name, or pass a CIK number directly."
    )


def list_fund_filings(sec: SEC, cik: str) -> list[dict]:
    """N-CSR and N-CSRS XBRL filings for a CIK, newest-first."""
    r = sec.json(f"https://data.sec.gov/submissions/CIK{cik}.json")["filings"]["recent"]
    out = []
    forms_set = set(FUND_FORMS)
    for i, f in enumerate(r["form"]):
        if f in forms_set and r["isXBRL"][i]:
            out.append({
                "form": f,
                "accession": r["accessionNumber"][i],
                "filed": r["filingDate"][i],
                "period": r["reportDate"][i],
                "primary_doc": r["primaryDocument"][i],
            })
    if not out:
        raise ValueError(
            f"No N-CSR/N-CSRS XBRL filings found for CIK {cik}. "
            f"Structured fund data requires filings from 2022 or later."
        )
    return out  # SEC returns newest-first


def list_prospectus_filings(sec: SEC, cik: str) -> list[dict]:
    """485BPOS XBRL filings for a CIK, newest-first."""
    r = sec.json(f"https://data.sec.gov/submissions/CIK{cik}.json")["filings"]["recent"]
    out = []
    forms_set = set(PROSPECTUS_FORMS)
    for i, f in enumerate(r["form"]):
        if f in forms_set and r["isXBRL"][i]:
            out.append({
                "form": f,
                "accession": r["accessionNumber"][i],
                "filed": r["filingDate"][i],
                "period": r["reportDate"][i],
                "primary_doc": r["primaryDocument"][i],
            })
    if not out:
        raise ValueError(
            f"No 485BPOS XBRL filings found for CIK {cik}. "
            f"Prospectus fee data requires a recent 485BPOS filing."
        )
    return out


# ----------------------------------------------------------- fetch & parse

def fetch_fund_resources(sec: SEC, ticker_or_cik: str, nth: int = 0):
    """Fetch and parse XBRL resources for one fund filing.

    Returns (ctxs, store, meta).
    """
    cik, name, series_id, class_id = fund_ticker_to_cik(sec, ticker_or_cik)
    filings = list_fund_filings(sec, cik)
    if len(filings) <= nth:
        raise ValueError(
            f"Only {len(filings)} fund filings for {ticker_or_cik}; nth={nth} out of range."
        )

    filing = filings[nth]
    files = locate_files(sec, cik, filing["accession"])
    if not files.instance:
        raise RuntimeError(f"No XBRL instance in {filing['accession']}")

    ctxs, store = parse_instance(sec.get(files.instance).content)

    meta = {
        "ticker": ticker_or_cik.upper(),
        "cik": cik,
        "company": name,
        "series_id": series_id,
        "class_id": class_id,
        **filing,
    }
    return ctxs, store, meta


def fetch_prospectus_resources(sec: SEC, ticker_or_cik: str, nth: int = 0):
    """Fetch and parse XBRL resources for one 485BPOS prospectus filing.

    Returns (ctxs, store, meta).
    """
    cik, name, series_id, class_id = fund_ticker_to_cik(sec, ticker_or_cik)
    filings = list_prospectus_filings(sec, cik)
    if len(filings) <= nth:
        raise ValueError(
            f"Only {len(filings)} prospectus filings for {ticker_or_cik}; nth={nth} out of range."
        )

    filing = filings[nth]
    files = locate_files(sec, cik, filing["accession"])
    if not files.instance:
        raise RuntimeError(f"No XBRL instance in {filing['accession']}")

    ctxs, store = parse_instance(sec.get(files.instance).content)

    meta = {
        "ticker": ticker_or_cik.upper(),
        "cik": cik,
        "company": name,
        "series_id": series_id,
        "class_id": class_id,
        **filing,
    }
    return ctxs, store, meta


# -------------------------------------------------- series / class filtering

def _class_labels(store: FactStore, ctxs: dict[str, Ctx]) -> dict[str, str]:
    """Build {ClassAxis member → human label} from ClassName facts,
    falling back to TradingSymbol."""
    labels: dict[str, str] = {}
    for local in ("ClassName", "TradingSymbol"):
        for f in store.by_local.get(local, []):
            ctx = ctxs.get(f["ctx"])
            if ctx is None or f["value"] is None:
                continue
            for ax, mem in ctx.dims:
                if ax.split(":")[-1] == "ClassAxis":
                    member = mem.split(":")[-1] if ":" in mem else mem
                    if member not in labels:
                        labels[member] = str(f["value"])
    return labels


def _class_labels_from_sec(sec: SEC, cik: str) -> dict[str, str]:
    """Build {ClassAxis member → ticker} from the SEC mutual fund ticker file.

    Used for 485BPOS filings which lack ClassName/TradingSymbol XBRL facts.
    """
    data = sec.json("https://www.sec.gov/files/company_tickers_mf.json")
    fields = data["fields"]
    idx = {f: i for i, f in enumerate(fields)}
    cik_int = int(cik)

    labels: dict[str, str] = {}
    for row in data["data"]:
        if row[idx["cik"]] == cik_int:
            class_id = row[idx["classId"]]
            symbol = row[idx["symbol"]]
            if class_id and symbol:
                labels[class_id + "Member"] = symbol
    return labels


def _series_members(
    store: FactStore, ctxs: dict[str, Ctx], class_id: str | None
) -> set[str] | None:
    """Return the set of ClassAxis member names that belong to the same fund
    series as `class_id`, or None to show everything.

    Uses the FundName fact: all classes sharing the same fund name are in the
    same series.
    """
    if not class_id:
        return None

    target_member = class_id + "Member"

    # {class_member → fund_name}
    member_fund: dict[str, str] = {}
    for f in store.by_local.get("FundName", []):
        ctx = ctxs.get(f["ctx"])
        if ctx is None or f["value"] is None:
            continue
        cm = _dim_value(ctx, "ClassAxis")
        if cm:
            member_fund[cm] = str(f["value"])

    target_fund = member_fund.get(target_member)
    if not target_fund:
        return None  # can't determine → show all

    return {m for m, fn in member_fund.items() if fn == target_fund}


# ----------------------------------------------------------- fund overview

def fund_overview(
    store: FactStore,
    ctxs: dict[str, Ctx],
    allowed_classes: set[str] | None = None,
) -> str:
    """Compact fund overview: key stats as a table with one column per share class."""
    class_labels = _class_labels(store, ctxs)

    by_class: dict[str, dict[str, str]] = defaultdict(dict)
    general: list[str] = []

    overview_concepts = [
        ("FundName",        "Fund"),
        ("ClassName",       "Class"),
        ("TradingSymbol",   "Ticker"),
        ("AssetsNet",       "Net Assets"),
        ("HoldingsCount",   "Holdings"),
        ("InvestmentCompanyPortfolioTurnover", "Turnover"),
        ("ExpenseRatioPct", "Expense Ratio"),
        ("ExpensesPaidAmt", "Expenses Paid"),
        ("AdvisoryFeesPaidAmt", "Advisory Fees"),
    ]

    for local_name, display in overview_concepts:
        for f in store.by_local.get(local_name, []):
            ctx = ctxs.get(f["ctx"])
            if ctx is None or f["value"] is None:
                continue

            class_mem = _dim_value(ctx, "ClassAxis")
            if allowed_classes and class_mem and class_mem not in allowed_classes:
                continue

            val = _fmt_value(f["value"], local_name)

            if class_mem:
                by_class[class_mem][display] = val
            else:
                general.append(f"  {display}: {val}")

    if not by_class and not general:
        return "No OEF overview facts found in this filing."

    lines = []
    if general:
        lines.extend(general)
        lines.append("")

    if by_class:
        all_metrics: list[str] = []
        for metrics in by_class.values():
            for m in metrics:
                if m not in all_metrics:
                    all_metrics.append(m)

        members = list(by_class.keys())
        nice = [class_labels.get(m, m) for m in members]

        header = "| |" + "|".join(f" {n} " for n in nice) + "|"
        sep = "|---|" + "|".join("---:" for _ in nice) + "|"
        lines.append(header)
        lines.append(sep)
        for metric in all_metrics:
            vals = [by_class[m].get(metric, "") for m in members]
            lines.append(f"| {metric} |" + "|".join(f" {v} " for v in vals) + "|")

    return "\n".join(lines)


# ----------------------------------------------------------- prospectus fees

PROSPECTUS_FEES = [
    ("MaximumSalesChargeImposedOnPurchasesOverOfferingPrice", "Max Sales Charge (Load)"),
    ("MaximumDeferredSalesChargeOverOther", "Max Deferred Sales Charge"),
    ("ManagementFeesOverAssets", "Management Fees"),
    ("DistributionAndService12b1FeesOverAssets", "12b-1 Fees"),
    ("OtherExpensesOverAssets", "Other Expenses"),
    ("AcquiredFundFeesAndExpensesOverAssets", "Acquired Fund Fees"),
    ("ExpensesOverAssets", "Total Operating Expenses"),
    ("FeeWaiverOrReimbursementOverAssets", "Fee Waiver"),
    ("NetExpensesOverAssets", "Net Expenses"),
]

PROSPECTUS_EXAMPLES = [
    ("ExpenseExampleYear01", "1 Year"),
    ("ExpenseExampleYear03", "3 Years"),
    ("ExpenseExampleYear05", "5 Years"),
    ("ExpenseExampleYear10", "10 Years"),
]


def _prospectus_series_filter(ctx: Ctx, series_id: str | None) -> bool:
    """Return True if this context belongs to the given series (LegalEntityAxis)."""
    if not series_id:
        return True
    member = _dim_value(ctx, "LegalEntityAxis")
    if member is None:
        return True  # no axis → fund-level fact, include it
    return member.startswith(series_id)


def fund_fees(
    store: FactStore,
    ctxs: dict[str, Ctx],
    series_id: str | None = None,
    class_id: str | None = None,
    sec: SEC | None = None,
    cik: str | None = None,
) -> str:
    """Render prospectus fee breakdown as markdown tables.

    Filters by LegalEntityAxis (series) and ClassAxis (share class).
    Returns shareholder fees, annual operating expenses, and expense examples.
    """
    # Discover class labels — XBRL facts first, SEC ticker file as fallback
    class_labels = _class_labels(store, ctxs)
    if not class_labels and sec and cik:
        class_labels = _class_labels_from_sec(sec, cik)

    # Collect per-class data for fees and examples
    fee_data: dict[str, dict[str, str]] = defaultdict(dict)   # {class_member: {label: val}}
    ex_data: dict[str, dict[str, str]] = defaultdict(dict)

    all_concepts = PROSPECTUS_FEES + PROSPECTUS_EXAMPLES
    example_concepts = {c for c, _ in PROSPECTUS_EXAMPLES}

    for local_name, display in all_concepts:
        for f in store.by_local.get(local_name, []):
            ctx = ctxs.get(f["ctx"])
            if ctx is None or f["value"] is None:
                continue

            # Series filter via LegalEntityAxis
            if not _prospectus_series_filter(ctx, series_id):
                continue

            class_mem = _dim_value(ctx, "ClassAxis")
            if not class_mem:
                continue  # prospectus fees are always per-class

            is_example = local_name in example_concepts

            # Format the value
            val = f["value"]
            if isinstance(val, float):
                if is_example:
                    # Expense examples are dollar amounts
                    val_str = f"${int(val):,}" if val == int(val) else f"${val:,.0f}"
                else:
                    # Fee percentages
                    val_str = f"{val:.2%}"
            else:
                val_str = str(val)

            target = ex_data if is_example else fee_data
            target[class_mem][display] = val_str

    if not fee_data and not ex_data:
        return "No prospectus fee data found in this filing."

    # Determine column order — if class_id given, put that class first
    all_members = list(dict.fromkeys(list(fee_data.keys()) + list(ex_data.keys())))
    if class_id:
        target_mem = class_id + "Member"
        if target_mem in all_members:
            all_members.remove(target_mem)
            all_members.insert(0, target_mem)

    nice = [class_labels.get(m, m) for m in all_members]

    lines: list[str] = []

    # --- Annual Operating Expenses table
    fee_rows = [display for _, display in PROSPECTUS_FEES]
    has_fees = any(
        fee_data.get(m, {}).get(display)
        for m in all_members
        for display in fee_rows
    )
    if has_fees:
        lines.append("### Annual Fund Operating Expenses")
        lines.append("")
        header = "| |" + "|".join(f" {n} " for n in nice) + "|"
        sep = "|---|" + "|".join("---:" for _ in nice) + "|"
        lines.append(header)
        lines.append(sep)
        for _, display in PROSPECTUS_FEES:
            vals = [fee_data.get(m, {}).get(display, "") for m in all_members]
            if any(vals):
                lines.append(f"| {display} |" + "|".join(f" {v} " for v in vals) + "|")
        lines.append("")

    # --- Expense Examples table
    ex_rows = [display for _, display in PROSPECTUS_EXAMPLES]
    has_examples = any(
        ex_data.get(m, {}).get(display)
        for m in all_members
        for display in ex_rows
    )
    if has_examples:
        lines.append("### Expense Example ($10,000 investment)")
        lines.append("")
        header = "| |" + "|".join(f" {n} " for n in nice) + "|"
        sep = "|---|" + "|".join("---:" for _ in nice) + "|"
        lines.append(header)
        lines.append(sep)
        for _, display in PROSPECTUS_EXAMPLES:
            vals = [ex_data.get(m, {}).get(display, "") for m in all_members]
            if any(vals):
                lines.append(f"| {display} |" + "|".join(f" {v} " for v in vals) + "|")

    return "\n".join(lines)


# ----------------------------------------------------------- search

def fund_search_tickers(sec: SEC, query: str, max_results: int = 20) -> list[dict]:
    """Search company_tickers_mf.json by symbol (partial match)."""
    data = sec.json("https://www.sec.gov/files/company_tickers_mf.json")
    fields = data["fields"]
    idx = {f: i for i, f in enumerate(fields)}

    qu = query.upper()
    results = []
    for row in data["data"]:
        symbol = (row[idx["symbol"]] or "").upper()
        if qu in symbol:
            results.append({
                "cik": str(row[idx["cik"]]),
                "series_id": row[idx["seriesId"]],
                "class_id": row[idx["classId"]],
                "symbol": row[idx["symbol"]] or "",
            })
            if len(results) >= max_results:
                break
    return results


def fund_search_edgar(sec: SEC, query: str, max_results: int = 10) -> list[dict]:
    """Search EDGAR full-text for fund-related filings by name."""
    try:
        q = query.replace(" ", "+")
        url = f"https://efts.sec.gov/LATEST/search-index?q=%22{q}%22&forms=N-CSR,N-CSRS"
        data = sec.json(url)
        hits = data.get("hits", {}).get("hits", [])
        results = []
        seen = set()
        for h in hits[:max_results * 2]:
            src = h.get("_source", {})
            cik = str(src.get("entity_id", ""))
            if cik in seen:
                continue
            seen.add(cik)
            results.append({
                "company": src.get("entity_name", ""),
                "cik": cik,
                "filed": src.get("file_date", ""),
                "form": src.get("form_type", ""),
            })
            if len(results) >= max_results:
                break
        return results
    except Exception:
        return []


# ------------------------------------------------------------------- CLI

def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("ticker", help="Fund ticker (e.g. VFINX) or CIK number")
    ap.add_argument("--nth", type=int, default=0, help="0 = latest filing")
    ap.add_argument("--ua", default=os.environ.get("SEC_USER_AGENT"))
    a = ap.parse_args()

    sec = SEC(a.ua)

    print(f"Fetching fund data for {a.ticker}...")
    ctxs, store, meta = fetch_fund_resources(sec, a.ticker, a.nth)
    allowed = _series_members(store, ctxs, meta.get("class_id"))

    print(
        f"\n{meta['company']} (CIK {meta['cik']}) "
        f"{meta['form']} for {meta['period']}, filed {meta['filed']}"
    )
    if meta.get("series_id"):
        print(f"  Series: {meta['series_id']}  Class: {meta['class_id']}")

    print(f"\n{fund_overview(store, ctxs, allowed)}")


if __name__ == "__main__":
    main()
