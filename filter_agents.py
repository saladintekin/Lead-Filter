#!/usr/bin/env python3
"""filter_agents.py

Filter and rank agents from an Apify Zillow agent scraper export
(memo23/zillow-agents-leads-scraper-ppe) into a ranked cold-call list.

Usage:
    python filter_agents.py <input.csv>

Writes `call_list_ranked.csv` next to the input file and prints a summary.

The export is heavily flattened (nested JSON -> dotted/slashed columns,
~1700 columns). We read the header and pull only the EXACT columns we
need by name; we never assume positions or the full schema.
"""

import csv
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
    """Fetch a column value as a stripped string; '' if column is absent."""
    return (row.get(column) or "").strip()


def categorize(row):
    """team_lead > on_team > solo, per the prompt's precedence."""
    if get(row, COL_TEAM_LEAD):
        return "team_lead"
    if get(row, COL_TEAM_DISCLAIMER):
        return "on_team"
    return "solo"


def main():
    if len(sys.argv) != 2:
        print("Usage: python filter_agents.py <input.csv>", file=sys.stderr)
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

    # csv field size can be large on these wide exports; raise the limit.
    try:
        csv.field_size_limit(sys.maxsize)
    except OverflowError:
        csv.field_size_limit(2**31 - 1)

    with open(input_path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)

        # ---- PASS 1: hard filters + dedupe ----
        for row in reader:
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

        scored.append({
            "score": round(score, 2),
            "category": categorize(row),
            "name": get(row, COL_NAME),
            "cell": get(row, COL_CELL),
            "email": get(row, COL_EMAIL),
            "sales_last_12mo": sales_12mo,
            "active_listings": listings,
            "total_sales": total_sales,
            "url": get(row, COL_URL),
        })

    # highest score first
    scored.sort(key=lambda a: a["score"], reverse=True)

    # ---- write output ----
    out_columns = ["rank", "score", "category", "name", "cell", "email",
                   "sales_last_12mo", "active_listings", "total_sales", "url"]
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
