#!/usr/bin/env python3
"""
bdc_holdings.py — Per-investment SOI data for BDCs and interval funds.

Reads InvestmentIdentifierAxis facts from the XBRL filing and builds a
flat table with one row per investment (tranche).

The investment member label encodes company name, tranche index, and
affiliation ("Company Name N | Affiliation Type").  Some filers (ADS-style)
encode industry, type, rate, and maturity in the label as well.

Concepts pulled per investment:
  Amounts: InvestmentOwnedAtFairValue, InvestmentOwnedAtCost,
           InvestmentOwnedBalancePrincipalAmount, InvestmentOwnedPercentOfNetAssets
  Rates:   InvestmentInterestRate, InvestmentBasisSpreadVariableRate,
           InvestmentInterestRateFloor, InvestmentInterestRatePaidInKind
  Dates:   InvestmentMaturityDate, InvestmentAcquisitionDate
           (filer-dependent — absent for BCRED/ARCC)
  Type:    InvestmentVariableInterestRateTypeExtensibleEnumeration (ADS-style)
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import date

from sec_statements import (
    SEC, Ctx, FactStore,
    fetch_filing_resources, list_filings, ticker_to_cik, locate_files,
    parse_instance, parse_labels, STD_LABEL, humanize,
)

# ------------------------------------------------------------------ constants

# Amount concepts — instant (balance-sheet date)
_AMOUNT_CONCEPTS = [
    "InvestmentOwnedAtFairValue",
    "InvestmentOwnedAtCost",
    "InvestmentOwnedBalancePrincipalAmount",
    "InvestmentOwnedBalanceShares",
    "InvestmentOwnedPercentOfNetAssets",
]
# Rate concepts — may be instant or duration; we take ctx.end == balance_sheet_date
_RATE_CONCEPTS = [
    "InvestmentInterestRate",
    "InvestmentBasisSpreadVariableRate",
    "InvestmentInterestRateFloor",
    "InvestmentInterestRatePaidInKind",
]
# Date/text concepts — stored as strings, not floats
_TEXT_CONCEPTS = [
    "InvestmentMaturityDate",
    "InvestmentAcquisitionDate",
    "InvestmentVariableInterestRateTypeExtensibleEnumeration",
]
# Optional commitment concepts
_COMMITMENT_CONCEPTS = [
    "InvestmentCompanyFinancialCommitmentToInvesteeFutureAmount",
]

ALL_CONCEPTS = _AMOUNT_CONCEPTS + _RATE_CONCEPTS + _TEXT_CONCEPTS + _COMMITMENT_CONCEPTS


# ------------------------------------------------------------------ helpers

def _get_label(labels: dict, qname: str) -> str:
    return (labels.get(qname, {}).get(STD_LABEL)
            or humanize(qname.split(":")[-1]))


def _parse_member_label(raw: str) -> dict:
    """
    Parse an InvestmentIdentifierAxis member label into structured fields.

    BCRED style:  "Company Name N | Non-Affiliated Issuer"
    ADS style:    "Industry Company Name Investment Type First Lien ... Rate ... Maturity ..."

    Returns dict with keys: company_name, raw_label, affiliation,
    industry (None if not parseable), investment_type (None if not parseable).
    """
    label = raw.strip()
    # Strip XBRL boilerplate "[Member]" suffix
    label = re.sub(r'\s*\[Member\]$', '', label, flags=re.IGNORECASE).strip()

    result = {
        "raw_label": label,
        "company_name": label,
        "affiliation": None,
        "industry": None,
        "investment_type": None,
    }

    # --- Affiliation: "... | Non-Affiliated Issuer" or "... | Affiliated Issuer, ..."
    if " | " in label:
        parts = label.rsplit(" | ", 1)
        core, affil_raw = parts[0].strip(), parts[1].strip()
        # Normalize affiliation
        al = affil_raw.lower()
        if "non" in al and ("affiliate" in al or "affiliated" in al):
            result["affiliation"] = "Non-Affiliated Issuer"
        elif "controlled" in al:
            result["affiliation"] = "Affiliated Issuer, Controlled"
        elif "affiliate" in al or "affiliated" in al:
            result["affiliation"] = "Affiliated Issuer, Non-Controlled"
        else:
            result["affiliation"] = affil_raw
        label = core

    # --- ADS-style rich label: starts with industry, contains "Investment Type ..."
    # Format: "Industry CompanyName Investment Type <type> [Rate/Floor/Maturity info]"
    type_match = re.search(r'\bInvestment\s+Type\s+', label, re.IGNORECASE)
    if type_match:
        # Everything before "Investment Type" = industry + company
        prefix = label[:type_match.start()].strip()
        type_rest = label[type_match.end():].strip()

        # Try to extract investment type (up to next keyword or end)
        # Common: "First Lien Secured Debt - Term Loan", "Common Equity - Equity Unit", etc.
        type_end = re.search(r'\b(Interest Rate|Maturity Date|Floor|E\+|S\+|\d+\.\d+%)',
                             type_rest, re.IGNORECASE)
        inv_type = type_rest[:type_end.start()].strip() if type_end else type_rest.strip()
        result["investment_type"] = re.sub(r'\s+-\s+.*', '', inv_type).strip() or None

        # Industry is the first "word group" in prefix (before the company name)
        # ADS uses "Industry CompanyShortName FullCompanyName" or just "Industry FullName"
        # Try known industry patterns (capitalized multi-word at start)
        industry_patterns = [
            r'^(Software)\b',
            r'^(Paper\s+&\s+Forest\s+Products)\b',
            r'^(Household\s+Products)\b',
            r'^(Commercial\s+Services\s+&\s+Supplies)\b',
            r'^(Financial\s+Services)\b',
            r'^(Health\s+Care\s+(?:Equipment\s+&\s+Services|Providers\s+&\s+Services|Technology)?)\b',
            r'^(IT\s+Services)\b',
            r'^(Media)\b',
            r'^(Diversified\s+(?:Financials?|Consumer))\b',
            r'^([A-Z][A-Za-z\s&]+?)\s+[A-Z]',  # general: leading title-case phrase
        ]
        for pat in industry_patterns:
            m = re.match(pat, prefix)
            if m:
                result["industry"] = m.group(1).strip()
                # Company name is whatever follows the industry
                company_part = prefix[m.end(1):].strip()
                result["company_name"] = company_part or prefix
                break
        else:
            result["company_name"] = prefix
        return result

    # --- BCRED style: "Company Name N" (tranche number at end)
    # Remove trailing tranche disambiguator " N" (single digit/letter, preceded by space)
    company = label
    result["company_name"] = company.strip()
    return result


def _fmt_rate(v) -> str | None:
    """Format a rate value as percentage string."""
    if v is None:
        return None
    try:
        f = float(v)
        return f"{f:.4%}".rstrip('0').rstrip('.')
    except (TypeError, ValueError):
        return str(v)


def _fmt_amount(v, decimals: str | None = None) -> float | None:
    """Return float amount, or None."""
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ core

def _fetch_bdc_filing(sec: SEC, ticker_or_cik: str, period: str, nth: int):
    """Return (pre, lab, ctxs, store, meta) for a BDC filing."""
    if period == "annual":
        from sec_statements import _d
        for form in ("10-K", "20-F"):
            try:
                return fetch_filing_resources(sec, ticker_or_cik, form, nth)
            except Exception:
                continue
        raise ValueError(f"No annual filing found for {ticker_or_cik}")
    else:
        return fetch_filing_resources(sec, ticker_or_cik, "10-Q", nth)


def build_holdings(
    sec: SEC,
    ticker_or_cik: str,
    period: str = "quarterly",
    nth: int = 0,
    include_prior: bool = False,
) -> tuple[list[dict], dict]:
    """
    Build the per-investment holdings table from XBRL.

    Returns (rows, meta) where:
      rows: list of dicts, one per investment × period.
      meta: filing metadata dict (company, accession, period, net_assets).
    """
    resources = _fetch_bdc_filing(sec, ticker_or_cik, period, nth)
    pre, lab, cal, ctxs, store, roles, summary, meta = resources
    balance_sheet_date = date.fromisoformat(meta["period"])

    # Determine which dates to include
    if include_prior:
        allowed_dates = None          # all dates
    else:
        allowed_dates = {balance_sheet_date}

    # Collect InvestmentIdentifierAxis facts, grouped by (member, ctx_end_date)
    # member → date → concept_local → (value, unit, decimals)
    inv_data: dict[str, dict[date, dict]] = defaultdict(lambda: defaultdict(dict))
    member_labels: dict[str, str] = {}  # member_qname → human label

    for local_name, facts in store.by_local.items():
        # Only harvest concepts we care about (by local name)
        concept_local = local_name  # already the local name key
        if concept_local not in {c for c in ALL_CONCEPTS}:
            # Also accept extension concepts that share a local suffix
            is_known = any(concept_local == c or concept_local.endswith(c)
                           for c in ALL_CONCEPTS)
            if not is_known:
                continue

        for f in facts:
            ctx = ctxs.get(f["ctx"])
            if ctx is None or not ctx.dims:
                continue
            # Must have EXACTLY one dimension: InvestmentIdentifierAxis
            if len(ctx.dims) != 1:
                continue
            ax_local = ctx.dims[0][0].split(":")[-1]
            if ax_local != "InvestmentIdentifierAxis":
                continue
            member = ctx.dims[0][1]  # full qname of investment member
            end_date = ctx.end

            if allowed_dates and end_date not in allowed_dates:
                continue
            if f["value"] is None:
                continue

            # Record the label for this member
            if member not in member_labels:
                member_labels[member] = _get_label(lab, member)

            key = (member, end_date)
            existing = inv_data[key]
            # For each concept, keep only the first value (there shouldn't be duplicates)
            if concept_local not in existing:
                existing[concept_local] = {
                    "value": f["value"],
                    "unit": f.get("unit"),
                    "decimals": f.get("decimals"),
                    "qname": f["qname"],
                }

    # --- Net assets (for context in summary) ---
    net_assets = _get_net_assets(store, ctxs, balance_sheet_date)

    # Build output rows
    rows = []
    for (member, end_date), concepts in sorted(
        inv_data.items(), key=lambda x: (x[0][1], x[0][0])
    ):
        raw_label = member_labels.get(member, member.split(":")[-1])
        parsed = _parse_member_label(raw_label)

        fv_rec = concepts.get("InvestmentOwnedAtFairValue", {})
        cost_rec = concepts.get("InvestmentOwnedAtCost", {})
        par_rec = concepts.get("InvestmentOwnedBalancePrincipalAmount", {})
        shares_rec = concepts.get("InvestmentOwnedBalanceShares", {})
        pct_rec = concepts.get("InvestmentOwnedPercentOfNetAssets", {})
        rate_rec = concepts.get("InvestmentInterestRate", {})
        spread_rec = concepts.get("InvestmentBasisSpreadVariableRate", {})
        floor_rec = concepts.get("InvestmentInterestRateFloor", {})
        pik_rec = concepts.get("InvestmentInterestRatePaidInKind", {})
        maturity_rec = concepts.get("InvestmentMaturityDate", {})
        acq_rec = concepts.get("InvestmentAcquisitionDate", {})
        refrate_rec = concepts.get("InvestmentVariableInterestRateTypeExtensibleEnumeration", {})
        commit_rec = concepts.get("InvestmentCompanyFinancialCommitmentToInvesteeFutureAmount", {})

        fv = _fmt_amount(fv_rec.get("value"))
        pik_rate_val = _fmt_amount(pik_rec.get("value"))
        spread_val = _fmt_amount(spread_rec.get("value"))

        # Currency: from the FV fact's unit (usually 'usd', 'eur', etc.)
        currency = (fv_rec.get("unit") or "").lower().split("/")[0] if fv_rec else None

        pct_val = _fmt_amount(pct_rec.get("value"))

        # Exclude JV sub-investments, cash equivalents, and subsidiary positions
        if _is_supplemental(raw_label, fv, pct_val, net_assets, member_qname=member):
            continue

        row = {
            "investment_id": member,
            "raw_label": raw_label,
            "company_name": parsed["company_name"],
            "industry": parsed["industry"],
            "investment_type": parsed["investment_type"],
            "affiliation": parsed["affiliation"],
            "country": None,          # not in XBRL for most filers
            "currency": currency or None,
            "reference_rate": (refrate_rec.get("value") if refrate_rec else None),
            "spread": spread_val,
            "floor": _fmt_amount(floor_rec.get("value")),
            "all_in_rate": _fmt_amount(rate_rec.get("value")),
            "pik_rate": pik_rate_val,
            "pik_flag": bool(pik_rate_val and pik_rate_val > 0),
            "maturity_date": maturity_rec.get("value") if maturity_rec else None,
            "acquisition_date": acq_rec.get("value") if acq_rec else None,
            "par": _fmt_amount(par_rec.get("value")),
            "shares": _fmt_amount(shares_rec.get("value")),
            "cost": _fmt_amount(cost_rec.get("value")),
            "fair_value": fv,
            "pct_net_assets": pct_val,
            "unfunded_commitment": _fmt_amount(commit_rec.get("value")),
            "non_accrual": None,      # not in XBRL for BCRED/ADS; HTML footnote only
            "period_end": end_date.isoformat(),
            "source": meta["accession"],
        }
        rows.append(row)

    # --- Sector aggregates from InvestmentTypeAxis and industry axis ---
    # These provide type/industry breakdowns for filers where individual investments
    # lack type/industry context (e.g., BCRED).
    nondim_fv = _get_nondim_fv(store, ctxs, balance_sheet_date)
    type_agg = _get_axis_fv_aggregates(
        store, ctxs, lab, "InvestmentTypeAxis", balance_sheet_date, nondim_fv)
    industry_agg = _get_axis_fv_aggregates(
        store, ctxs, lab,
        "EquitySecuritiesByIndustryAxis",   # BCRED / ARCC
        balance_sheet_date, nondim_fv)
    if not industry_agg:
        industry_agg = _get_axis_fv_aggregates(
            store, ctxs, lab,
            "InvestmentIndustrySectorAxis",  # ADS / other filers
            balance_sheet_date, nondim_fv)

    meta_out = dict(meta)
    meta_out["net_assets"] = net_assets
    meta_out["balance_sheet_date"] = balance_sheet_date.isoformat()
    meta_out["type_aggregates"] = type_agg
    meta_out["industry_aggregates"] = industry_agg
    return rows, meta_out


def _get_net_assets(store: FactStore, ctxs: dict, balance_sheet_date: date) -> float | None:
    """Find net assets for BDCs (equity, not total assets).

    Priority: StockholdersEquity / NetAssets / PartnersCapital before AssetsNet,
    since BDCs tag their balance-sheet 'Total Assets' as Assets/AssetsNet, not
    their 'Net Assets' (= Total Assets - Total Liabilities).
    """
    for local in ("NetAssets", "StockholdersEquity", "PartnersCapital", "AssetsNet"):
        for f in store.by_local.get(local, []):
            ctx = ctxs.get(f["ctx"])
            if (ctx is None or ctx.dims or not isinstance(f["value"], float)):
                continue
            if ctx.end == balance_sheet_date and ctx.start is None:
                return f["value"]
    return None


def _get_nondim_fv(store: FactStore, ctxs: dict, balance_sheet_date: date) -> float | None:
    """Return the largest non-dimensional InvestmentOwnedAtFairValue at the balance date."""
    best: float | None = None
    for f in store.by_local.get("InvestmentOwnedAtFairValue", []):
        ctx = ctxs.get(f["ctx"])
        if (ctx is None or ctx.dims or ctx.start is not None
                or ctx.end != balance_sheet_date
                or not isinstance(f["value"], float)):
            continue
        if best is None or f["value"] > best:
            best = f["value"]
    return best


def _get_axis_fv_aggregates(
    store: FactStore,
    ctxs: dict,
    lab: dict,
    axis_local: str,
    balance_sheet_date: date,
    nondim_total: float | None,
) -> list[tuple[str, float]]:
    """Return (label, fv) pairs for the named axis members at the balance sheet date.

    Strategy:
    1. Try 1-dim facts (axis only) first — most precise.
    2. Fall back to multi-dim facts where this axis is one dimension.
       In that case, aggregate (sum) by member across all other dimensions,
       but SKIP contexts that also have LegalEntityAxis (JV entity sub-schedules).

    Excludes roll-up members whose FV >= 95% of nondim_total.
    Returns results sorted descending by FV.
    """
    threshold = (nondim_total or 0) * 0.95  # >= 95% of total → roll-up

    def _member_label(member: str) -> str:
        raw = lab.get(member, {}).get(STD_LABEL) or humanize(member.split(":")[-1])
        return re.sub(r'\s*\[Member\]$', '', raw).strip()

    # 1. Try 1-dim facts
    seen_1dim: dict[str, float] = {}
    for f in store.by_local.get("InvestmentOwnedAtFairValue", []):
        ctx = ctxs.get(f["ctx"])
        if (ctx is None or len(ctx.dims) != 1 or ctx.start is not None
                or ctx.end != balance_sheet_date
                or not isinstance(f["value"], float)):
            continue
        ax_local = ctx.dims[0][0].split(":")[-1]
        if ax_local != axis_local:
            continue
        member = ctx.dims[0][1]
        if member not in seen_1dim and (threshold == 0 or f["value"] < threshold):
            seen_1dim[member] = f["value"]

    if seen_1dim:
        return sorted(
            [(_member_label(m), v) for m, v in seen_1dim.items()],
            key=lambda x: -x[1],
        )

    # 2. Multi-dim: aggregate by member across other dimensions.
    # Skip: roll-ups, JV entity contexts (LegalEntityAxis present).
    sums: dict[str, float] = defaultdict(float)
    seen_ctx: set[str] = set()  # deduplicate by context id per member
    for f in store.by_local.get("InvestmentOwnedAtFairValue", []):
        ctx = ctxs.get(f["ctx"])
        if (ctx is None or ctx.start is not None
                or ctx.end != balance_sheet_date
                or not isinstance(f["value"], float)):
            continue
        axes = {d[0].split(":")[-1]: d[1] for d in ctx.dims}
        if axis_local not in axes:
            continue
        # Skip JV entity contexts
        if "LegalEntityAxis" in axes:
            continue
        member = axes[axis_local]
        ctx_key = f"{member}:{f['ctx']}"
        if ctx_key in seen_ctx:
            continue
        seen_ctx.add(ctx_key)
        sums[member] += f["value"]

    # Heuristic: if the total >> nondim_total, we're double-counting.
    # In that case, return only the largest N members (the dominant leaf-level types).
    result = [(m, v) for m, v in sums.items() if threshold == 0 or v < threshold]

    return sorted(
        [(_member_label(m), v) for m, v in result],
        key=lambda x: -x[1],
    )


# Keywords that identify cash / money-market instruments (not portfolio investments).
_CASH_KEYWORDS = (
    "money market",
    "cash management",
    "liquidity fund",
    "cash and cash equivalents",
    "treasury obligations cash",
)

# Pattern matching "JV LP" with possible whitespace between letters (humanize artifact).
_JV_LP_RE = re.compile(r'j\s*v\s+l\s*p', re.IGNORECASE)


def _is_cash_equivalent(label: str) -> bool:
    """Return True if the investment label identifies a cash/money-market instrument.
    Normalizes whitespace before matching to handle humanize() output.
    """
    ll = re.sub(r'\s+', ' ', label).lower()
    return any(kw in ll for kw in _CASH_KEYWORDS)


def _is_supplemental(raw_label: str, fv: float | None,
                     pct: float | None, net_assets: float | None,
                     member_qname: str = "") -> bool:
    """Return True if this investment should be excluded from main holdings.

    Excludes:
      1. Cash / money-market equivalents
      2. JV sub-investments — labels ending '| <Entity> JV LP'
      3. Mislabeled JV subs — implied net assets < 20% of main portfolio NA

    Checks both the humanized raw_label AND the member_qname (for BCRED-style filers
    where the qname is a readable string without a namespace prefix).
    """
    # Gather candidate texts for detection.
    # BCRED qnames have no ":" and ARE human-readable ("Other Cash and Cash Equivalents").
    # Standard qnames have ":" (e.g., "us-gaap:InvestmentOwnedAtFairValue") and
    # the local part is camelCase — the humanized raw_label is used for those.
    texts: list[str] = [re.sub(r'\s+', ' ', raw_label).strip()]
    if member_qname and ":" not in member_qname:
        texts.append(member_qname.strip())

    # 1. Cash / money market
    for t in texts:
        if _is_cash_equivalent(t):
            return True

    # 2. JV sub-investment: check affiliation suffix after " | " or "|"
    for t in texts:
        label_clean = re.sub(r'\s*\[Member\]$', '', t).strip()
        affil_part: str | None = None
        if " | " in label_clean:
            affil_part = label_clean.rsplit(" | ", 1)[1].strip()
        elif "|" in label_clean:
            affil_part = label_clean.rsplit("|", 1)[1].strip()
        if affil_part and _JV_LP_RE.search(affil_part):
            return True

    # 3. Mislabeled JV sub via implied net assets (e.g., filer used company name as affil)
    if (net_assets and fv and pct and pct > 0 and fv >= 1_000_000):
        implied_na = fv / pct
        if implied_na < net_assets * 0.20:
            return True

    return False


# ------------------------------------------------------------------ filtering

def _apply_filters(rows: list[dict], filters: dict | None) -> list[dict]:
    if not filters:
        return rows
    result = rows
    if "industry" in filters and filters["industry"]:
        v = filters["industry"].lower()
        result = [r for r in result if r.get("industry") and v in r["industry"].lower()]
    if "investment_type" in filters and filters["investment_type"]:
        v = filters["investment_type"].lower()
        result = [r for r in result if r.get("investment_type") and v in r["investment_type"].lower()]
    if "affiliation" in filters and filters["affiliation"]:
        v = filters["affiliation"].lower()
        result = [r for r in result if r.get("affiliation") and v in r["affiliation"].lower()]
    if "non_accrual" in filters:
        val = filters["non_accrual"]
        result = [r for r in result if r.get("non_accrual") == val]
    if "pik_flag" in filters:
        val = bool(filters["pik_flag"])
        result = [r for r in result if bool(r.get("pik_flag")) == val]
    if "company_contains" in filters and filters["company_contains"]:
        v = filters["company_contains"].lower()
        result = [r for r in result if v in r.get("company_name", "").lower()
                  or v in r.get("raw_label", "").lower()]
    return result


# ------------------------------------------------------------------ formatting

def _fmt_val(v, pct: bool = False) -> str:
    if v is None:
        return ""
    if pct:
        try:
            return f"{float(v):.2%}"
        except (TypeError, ValueError):
            return str(v)
    try:
        f = float(v)
        if abs(f) >= 1_000_000:
            return f"{f:,.0f}"
        if abs(f) < 1 and f != 0:
            return f"{f:.4%}".rstrip('0').rstrip('.')
        return f"{f:,.2f}".rstrip('0').rstrip('.')
    except (TypeError, ValueError):
        return str(v)


def format_holdings_table(
    rows: list[dict],
    total_rows: int,
    meta: dict,
    offset: int = 0,
    limit: int = 200,
    fmt: str = "table",
) -> str:
    """Format holdings rows as a markdown table or CSV."""
    company = meta.get("company", "")
    bs_date = meta.get("balance_sheet_date", meta.get("period", ""))
    filed = meta.get("filed", "")
    accession = meta.get("accession", "")
    net_assets = meta.get("net_assets")
    na_str = f"  |  Net Assets: ${net_assets:,.0f}" if net_assets else ""

    header = (f"{company} | Schedule of Investments | {bs_date} (filed {filed})"
              f"{na_str}")
    if total_rows > limit:
        paging = f"Showing {offset + 1}–{min(offset + limit, total_rows)} of {total_rows} investments"
    else:
        paging = f"{total_rows} investments"
    header = f"{header}\n{paging}\n"

    page = rows[offset: offset + limit]

    if fmt == "csv":
        import io, csv
        buf = io.StringIO()
        if not page:
            return header + "(no investments match)"
        fieldnames = list(page[0].keys())
        w = csv.DictWriter(buf, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(page)
        return header + buf.getvalue()

    # Markdown table
    # Choose which columns to show (skip null-only columns)
    all_keys = [
        "company_name", "industry", "investment_type", "affiliation",
        "currency", "reference_rate", "spread", "floor", "all_in_rate",
        "pik_rate", "maturity_date", "par", "cost", "fair_value", "pct_net_assets",
        "non_accrual",
    ]
    # Filter to columns that have at least one non-null value
    visible = [k for k in all_keys
               if any(r.get(k) not in (None, "") for r in page)]
    if not visible:
        return header + "(no data)"

    # Column display names
    names = {
        "company_name": "Company", "industry": "Industry",
        "investment_type": "Type", "affiliation": "Affiliation",
        "currency": "CCY", "reference_rate": "Ref Rate",
        "spread": "Spread", "floor": "Floor", "all_in_rate": "All-in Rate",
        "pik_rate": "PIK Rate", "maturity_date": "Maturity",
        "par": "Par / Principal", "cost": "Cost", "fair_value": "Fair Value",
        "pct_net_assets": "% Net Assets", "non_accrual": "Non-Accrual",
    }
    pct_cols = {"pct_net_assets", "spread", "floor", "all_in_rate", "pik_rate"}

    col_headers = " | ".join(names.get(k, k) for k in visible)
    sep = "|".join("---:" if k in {"par", "cost", "fair_value", "pct_net_assets",
                                    "spread", "floor", "all_in_rate", "pik_rate"}
                   else "---" for k in visible)
    lines = [header, f"| {col_headers} |", f"|{sep}|"]
    for r in page:
        cells = []
        for k in visible:
            v = r.get(k)
            if k in pct_cols and v is not None:
                cells.append(_fmt_val(v, pct=True))
            elif k in {"par", "cost", "fair_value"}:
                cells.append(_fmt_val(v))
            else:
                cells.append(str(v) if v not in (None, "") else "")
        lines.append("| " + " | ".join(cells) + " |")

    lines.append(f"\nSource: accession {accession}")
    return "\n".join(lines)


# ------------------------------------------------------------------ summary

def holdings_summary(rows: list[dict], net_assets: float | None,
                     meta: dict | None = None) -> str:
    """Compute and format summary statistics over a list of holding rows.

    meta (optional): the metadata dict from build_holdings, used to include
    InvestmentTypeAxis and industry axis aggregates for filers like BCRED where
    individual investments are not tagged with type/industry.
    """
    if not rows:
        return "No holdings data."

    total_fv = sum(r["fair_value"] for r in rows if r.get("fair_value") is not None)
    total_cost = sum(r["cost"] for r in rows if r.get("cost") is not None)
    n = len(rows)

    lines = [
        f"Position count:  {n:,}",
        f"Total fair value: ${total_fv:,.0f}",
        f"Total cost:       ${total_cost:,.0f}",
    ]

    # By investment type: prefer per-investment data; fall back to axis aggregates
    by_type: dict = defaultdict(float)
    for r in rows:
        t = r.get("investment_type")
        if t and r.get("fair_value") is not None:
            by_type[t] += r["fair_value"]

    type_agg = (meta or {}).get("type_aggregates") or []
    if by_type:
        lines.append("\nFair Value by Investment Type (per-investment):")
        for t, v in sorted(by_type.items(), key=lambda x: -x[1]):
            pct = v / total_fv * 100 if total_fv else 0
            lines.append(f"  {t[:40]:40s}  ${v:>18,.0f}  ({pct:.1f}%)")
    elif type_agg:
        lines.append("\nFair Value by Investment Type (axis aggregates):")
        for lbl, v in type_agg:
            pct = v / total_fv * 100 if total_fv else 0
            lines.append(f"  {lbl[:40]:40s}  ${v:>18,.0f}  ({pct:.1f}%)")

    # By industry: prefer per-investment; fall back to axis aggregates
    by_ind: dict = defaultdict(float)
    for r in rows:
        ind = r.get("industry")
        if ind and r.get("fair_value") is not None:
            by_ind[ind] += r["fair_value"]

    industry_agg = (meta or {}).get("industry_aggregates") or []
    if by_ind:
        lines.append("\nFair Value by Industry (top 10, per-investment):")
        for ind, v in sorted(by_ind.items(), key=lambda x: -x[1])[:10]:
            pct = v / total_fv * 100 if total_fv else 0
            lines.append(f"  {ind[:40]:40s}  ${v:>18,.0f}  ({pct:.1f}%)")
    elif industry_agg:
        lines.append("\nFair Value by Industry (top 10, axis aggregates):")
        for lbl, v in industry_agg[:10]:
            pct = v / total_fv * 100 if total_fv else 0
            lines.append(f"  {lbl[:40]:40s}  ${v:>18,.0f}  ({pct:.1f}%)")

    # PIK summary
    pik_rows = [r for r in rows if r.get("pik_flag")]
    if pik_rows:
        pik_fv = sum(r["fair_value"] for r in pik_rows if r.get("fair_value") is not None)
        lines.append(f"\nPIK positions: {len(pik_rows):,}  FV ${pik_fv:,.0f}")

    # Non-accrual
    na_rows = [r for r in rows if r.get("non_accrual")]
    if na_rows:
        na_fv = sum(r["fair_value"] for r in na_rows if r.get("fair_value") is not None)
        lines.append(f"Non-accrual positions: {len(na_rows):,}  FV ${na_fv:,.0f}")
    else:
        lines.append("Non-accrual: not available from XBRL (see HTML footnotes)")

    # FV-weighted average spread
    fv_spread = [(r["fair_value"], r["spread"]) for r in rows
                 if r.get("fair_value") and r.get("spread") is not None]
    if fv_spread:
        total_fv_w = sum(fv for fv, _ in fv_spread)
        wav_spread = sum(fv * s for fv, s in fv_spread) / total_fv_w if total_fv_w else None
        if wav_spread is not None:
            lines.append(f"FV-weighted avg spread: {wav_spread:.2%}")

    # Net assets context
    if net_assets:
        lines.append(f"\nNet assets:  ${net_assets:,.0f}")
        if total_fv:
            lines.append(f"SOI FV / Net Assets: {total_fv / net_assets:.2%}")

    return "\n".join(lines)
