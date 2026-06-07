#!/usr/bin/env python3
"""filter_agents.py

Filter and rank agents from an Apify Zillow agent scraper export
(memo23/zillow-agents-leads-scraper-ppe) into a ranked cold-call list.

Usage:
    python filter_agents.py <input.csv | input.json>

Writes `call_list_ranked.csv` next to the input file and prints a summary.

Accepts either format from the scraper:
  * CSV  — already flattened to dotted/slashed columns (~1700 of them).
  * JSON — the native nested Apify dataset (a JSON array, or JSON Lines).
Nested JSON records are flattened to the SAME `parent/child` /
`parent/0/child` keys the CSV uses, so all downstream logic is identical.
We only ever pull the EXACT columns we need by name; we never assume
positions or the full schema.
"""

import csv
import json
import os
import sys

# ---------------------------------------------------------------------------
# TUNABLE CONSTANTS  (one-line edits)
# ---------------------------------------------------------------------------

# Drop any agent whose computed score is below this floor.
SCORE_FLOOR = 50

# Score weights. score = (sales_last_12mo * W) + (listings * W) + (total_sales * W)
WEIGHT_SALES_LAST_12MO = 2.0   # primary volume signal (recent production)
WEIGHT_ACTIVE_LISTINGS = 1.5   # current pipeline / active inventory
WEIGHT_TOTAL_SALES = 0.1       # all-time track record (small nudge)

# ---------------------------------------------------------------------------
# EXACT source column names from the scraper export (do not guess — these
# are the flattened dotted/slashed paths that exist in the file).
# ---------------------------------------------------------------------------

COL_NAME = "name"
COL_CELL = "phoneNumbers/cell"
COL_EMAIL = "email"
COL_SALES_12MO = "salesStats/salesLastTwelveMonths"
COL_TOTAL_SALES = "salesStats/totalSales"
COL_LISTINGS = "forSaleListings/listing_count"
COL_TEAM_DISCLAIMER = "salesStats/teamDisclaimer"
COL_TEAM_LEAD = "teamDisplayInformation/teamLeadInfo/children/0/name"
COL_URL = "url"

# Extra context columns to carry through to the call list.
COL_BUSINESS_PHONE = "phoneNumbers/business"
COL_BUSINESS_NAME = "businessName"
COL_BUSINESS_NAME_ALT = "professional/businessName"   # fallback if blank
COL_PRICE_RANGE = "salesStats/priceRange"             # e.g. "$28K-$2.7M" (combined)
COL_REVIEW_AVG = "reviewsSummary/average"             # star rating
COL_REVIEW_COUNT = "reviewsSummary/count"             # number of reviews

# Nested array column templates (flattened by the scraper). We collapse each
# array into one readable cell instead of exploding hundreds of columns.
SERVICE_AREA_TEXT_TMPL = "serviceAreas/%d/text"
PROF_INFO_TERM_TMPL = "professionalInformation/%d/term"
PROF_INFO_LINE_TMPL = "professionalInformation/%d/lines/%d"


def to_number(value):
    """Parse a numeric field safely. Blank/missing/non-numeric -> 0.

    Tolerates thousands separators, currency symbols and stray whitespace
    so a single bad cell never crashes a run.
    """
    if value is None:
        return 0
    text = str(value).strip()
    if not text:
        return 0
    # strip common noise: commas, currency, plus signs, whitespace
    cleaned = text.replace(",", "").replace("$", "").replace("+", "").strip()
    try:
        num = float(cleaned)
    except ValueError:
        return 0
    # return ints as ints for tidy output
    return int(num) if num == int(num) else num


def get(row, column):
    """Fetch a column value as a stripped string; '' if column is absent.

    Tolerates non-string values (JSON ints/floats/bools) by coercing to str,
    so the same accessor works for CSV rows and flattened JSON records.
    """
    value = row.get(column)
    if value is None:
        return ""
    return str(value).strip()


def categorize(row):
    """team_lead > on_team > solo, per the prompt's precedence."""
    if get(row, COL_TEAM_LEAD):
        return "team_lead"
    if get(row, COL_TEAM_DISCLAIMER):
        return "on_team"
    return "solo"


def business_name(row):
    """Prefer top-level businessName, fall back to professional/businessName."""
    return get(row, COL_BUSINESS_NAME) or get(row, COL_BUSINESS_NAME_ALT)


def split_price_range(row):
    """The export stores one combined string like '$28K-$2.7M'. Split into
    (min, max). If there's no separator, put the whole value in min."""
    raw = get(row, COL_PRICE_RANGE)
    if not raw:
        return "", ""
    if "-" in raw:
        low, high = raw.split("-", 1)
        return low.strip(), high.strip()
    return raw, ""


def join_indexed(row, template, sep="; ", cap=500):
    """Collapse a flattened array (e.g. serviceAreas/N/text) into one cell.
    Walks indices while the column exists in the header; skips blanks."""
    values = []
    i = 0
    while i < cap:
        key = template % i
        if key not in row:
            break
        val = (row.get(key) or "").strip()
        if val:
            values.append(val)
        i += 1
    return sep.join(values)


def collect_professional_information(row, cap=100):
    """Collapse professionalInformation sections (each a 'term' plus 'lines')
    into one readable cell: 'Broker address: ..., ... | Member since: ...'."""
    sections = []
    i = 0
    while i < cap:
        term_key = PROF_INFO_TERM_TMPL % i
        if term_key not in row:
            break
        term = (row.get(term_key) or "").strip()
        lines = _section_lines(row, i)
        if term and lines:
            sections.append(f"{term}: {lines}")
        elif lines:
            sections.append(lines)
        i += 1
    return " | ".join(sections)


def _section_lines(row, section_index, cap=50):
    """Join non-empty 'lines' under one professionalInformation section."""
    out = []
    j = 0
    while j < cap:
        key = PROF_INFO_LINE_TMPL % (section_index, j)
        if key not in row:
            break
        val = (row.get(key) or "").strip()
        if val:
            out.append(val)
        j += 1
    return ", ".join(out)


def flatten(obj, prefix="", out=None):
    """Flatten a nested JSON record into the scraper's dotted/slashed keys.

    Mirrors the CSV export's convention: nested dict -> 'parent/child',
    list element -> 'parent/0', 'parent/1'. Leaves only scalar leaves so
    every column constant defined above resolves the same as in the CSV.
    """
    if out is None:
        out = {}
    if isinstance(obj, dict):
        for key, val in obj.items():
            flatten(val, prefix + str(key) + "/", out)
    elif isinstance(obj, list):
        for i, val in enumerate(obj):
            flatten(val, prefix + str(i) + "/", out)
    else:
        # scalar leaf: prefix ends with '/', drop it for the column name
        out[prefix[:-1]] = obj
    return out


def _load_json_records(path):
    """Yield record dicts from a JSON array, an object, or JSON Lines."""
    with open(path, encoding="utf-8-sig") as f:
        text = f.read()
    text_stripped = text.lstrip()
    if text_stripped.startswith("["):
        data = json.loads(text)
    elif text_stripped.startswith("{"):
        # could be a single object, or {"items": [...]} style wrapper, or JSONL
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                data = data.get("items", data) if "items" in data else [data]
        except json.JSONDecodeError:
            data = [json.loads(line) for line in text.splitlines() if line.strip()]
    else:
        data = []
    for record in data:
        if isinstance(record, dict):
            yield record


def read_rows(path):
    """Yield row dicts (flattened) from either a CSV or a JSON/JSONL export."""
    ext = os.path.splitext(path)[1].lower()
    if ext in (".json", ".jsonl", ".ndjson"):
        for record in _load_json_records(path):
            yield flatten(record)
    else:
        # csv field size can be large on these wide exports; raise the limit.
        try:
            csv.field_size_limit(sys.maxsize)
        except OverflowError:
            csv.field_size_limit(2 ** 31 - 1)
        with open(path, newline="", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                yield row


def main():
    if len(sys.argv) != 2:
        print("Usage: python filter_agents.py <input.csv | input.json>",
              file=sys.stderr)
        sys.exit(1)

    input_path = sys.argv[1]
    if not os.path.isfile(input_path):
        print(f"Error: file not found: {input_path}", file=sys.stderr)
        sys.exit(1)

    output_path = os.path.join(os.path.dirname(os.path.abspath(input_path)),
                               "call_list_ranked.csv")

    total_in = 0
    dropped_no_phone = 0

    # Dedupe map. Key: url (or "name::"+name fallback when url is blank).
    # Value: the chosen row dict (highest totalSales wins on collision).
    deduped = {}
    duplicates_collapsed = 0

    # ---- PASS 1: hard filters + dedupe (works on CSV rows or flattened JSON) ----
    for row in read_rows(input_path):
        total_in += 1

        cell = get(row, COL_CELL)
        if not cell:
            dropped_no_phone += 1
            continue

        url = get(row, COL_URL)
        key = url if url else "name::" + get(row, COL_NAME)

        total_sales = to_number(row.get(COL_TOTAL_SALES))

        existing = deduped.get(key)
        if existing is None:
            deduped[key] = row
        else:
            duplicates_collapsed += 1
            # keep the row with the higher totalSales
            if total_sales > to_number(existing.get(COL_TOTAL_SALES)):
                deduped[key] = row

    # ---- PASS 2: score, floor, rank ----
    scored = []
    for row in deduped.values():
        sales_12mo = to_number(row.get(COL_SALES_12MO))
        listings = to_number(row.get(COL_LISTINGS))
        total_sales = to_number(row.get(COL_TOTAL_SALES))

        score = (sales_12mo * WEIGHT_SALES_LAST_12MO
                 + listings * WEIGHT_ACTIVE_LISTINGS
                 + total_sales * WEIGHT_TOTAL_SALES)

        if score < SCORE_FLOOR:
            continue

        price_min, price_max = split_price_range(row)
        scored.append({
            "score": round(score, 2),
            "category": categorize(row),
            "name": get(row, COL_NAME),
            "cell": get(row, COL_CELL),
            "business_phone": get(row, COL_BUSINESS_PHONE),
            "email": get(row, COL_EMAIL),
            "url": get(row, COL_URL),
            "sales_last_12mo": sales_12mo,
            "total_sales": total_sales,
            "active_listings": listings,
            "team_disclaimer": get(row, COL_TEAM_DISCLAIMER),
            "business_name": business_name(row),
            "price_range_min": price_min,
            "price_range_max": price_max,
            "review_rating": get(row, COL_REVIEW_AVG),
            "review_count": get(row, COL_REVIEW_COUNT),
            "service_areas": join_indexed(row, SERVICE_AREA_TEXT_TMPL),
            "professional_information": collect_professional_information(row),
        })

    # highest score first
    scored.sort(key=lambda a: a["score"], reverse=True)

    # ---- write output ----
    out_columns = ["rank", "score", "category", "name",
                   "cell", "business_phone", "email", "url",
                   "sales_last_12mo", "total_sales", "active_listings",
                   "team_disclaimer", "business_name",
                   "price_range_min", "price_range_max",
                   "review_rating", "review_count",
                   "service_areas", "professional_information"]
    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=out_columns)
        writer.writeheader()
        for i, agent in enumerate(scored, start=1):
            writer.writerow({"rank": i, **agent})

    # ---- console summary ----
    cat_counts = {"team_lead": 0, "on_team": 0, "solo": 0}
    for agent in scored:
        cat_counts[agent["category"]] += 1

    print("=" * 60)
    print("ZILLOW AGENT CALL-LIST FILTER")
    print("=" * 60)
    print(f"Total rows in:            {total_in}")
    print(f"Dropped (no cell phone):  {dropped_no_phone}")
    print(f"Duplicates collapsed:     {duplicates_collapsed}")
    print(f"Passed score floor (>={SCORE_FLOOR}): {len(scored)}")
    print("-" * 60)
    print("Final list by category:")
    print(f"  team_lead: {cat_counts['team_lead']}")
    print(f"  on_team:   {cat_counts['on_team']}  (volume numbers are team-inflated)")
    print(f"  solo:      {cat_counts['solo']}")
    print("-" * 60)
    print("Top 10 by score:")
    header = f"  {'score':>8}  {'category':<10}  {'12mo':>5}  {'list':>5}  name"
    print(header)
    for agent in scored[:10]:
        print(f"  {agent['score']:>8}  {agent['category']:<10}  "
              f"{agent['sales_last_12mo']:>5}  {agent['active_listings']:>5}  "
              f"{agent['name']}")
    print("-" * 60)
    print(f"Wrote {len(scored)} agents -> {output_path}")


if __name__ == "__main__":
    main()
