"""
Batch lead generator — fully automated, no human intervention per scrape.

Give it a CSV of industry/business-type + location rows. For each row (in order)
it fetches ~40-50 leads through the same scraper + scoring pipeline used by the
web app, de-duplicates across the whole run, and AUTO-WRITES a CSV file every
time 500 leads accumulate (leads_batch_001.csv, _002.csv, ...). A final file is
written for any remainder. (This is the command-line version of the web app's
"Bulk CSV" tab — both share app.run_batch.)

Usage:
    python batch_leads.py queries.csv
    python batch_leads.py queries.csv --source osm           # free, works now
    python batch_leads.py queries.csv --per-query 50 --batch-size 500
    python batch_leads.py queries.csv --out-dir output --delay 2 --save-db

Input CSV must have a header row. Recognised columns (case-insensitive):
    industry / business / business_type / type / category / keyword   (required)
    location / city / place / area                                    (required)
    limit / count / leads                                             (optional)
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
from datetime import datetime

# Importing app reuses the exact batch/normalize/scoring/export logic of the web app.
import app


def _stamp() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _progress(event: dict) -> None:
    etype = event.get("type")
    if etype == "row_start":
        print(f"[{_stamp()}] ({event['i']}/{event['n']}) Fetching '{event['industry']}' "
              f"in '{event['location']}' (up to {event['limit']})...", flush=True)
    elif etype == "file":
        tag = "final " if event.get("final") else ""
        print(f"[{_stamp()}]     >> Wrote {tag}{event['count']} leads -> "
              f"{os.path.basename(event['path'])} (total {event['total']})", flush=True)
    elif etype == "row_done":
        if event.get("status") == "error":
            print(f"[{_stamp()}]     ! Skipped — {event.get('error')}", flush=True)
        else:
            print(f"[{_stamp()}]     + {event.get('added', 0)} new "
                  f"(running total {event.get('total', 0)})", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Batch lead generator from a CSV of industry/location rows.")
    parser.add_argument("input_csv", help="Path to the input CSV (industry, location[, limit]).")
    parser.add_argument("--source", choices=["google", "osm"], default="google",
                        help="Lead source. 'google' = Google Places (needs billing); 'osm' = free OpenStreetMap.")
    parser.add_argument("--per-query", type=int, default=50, help="Leads to fetch per row (default 50; max 60).")
    parser.add_argument("--batch-size", type=int, default=500, help="Write a CSV file every N unique leads (default 500).")
    parser.add_argument("--out-dir", default="output", help="Folder for the output CSV files (default ./output).")
    parser.add_argument("--delay", type=float, default=2.0, help="Seconds to wait between rows (default 2).")
    parser.add_argument("--services", default=app.DEFAULT_SERVICES, help="Your startup services (for fit/recommendation).")
    parser.add_argument("--save-db", action="store_true", help="Also save leads into the app's SQLite CRM.")
    args = parser.parse_args()

    with open(args.input_csv, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            raise SystemExit(f"Input CSV '{args.input_csv}' is empty or has no header row.")
        queries = app.parse_query_rows(reader)
    if not queries:
        raise SystemExit("No valid (industry, location) rows found in the input CSV.")

    print(f"[{_stamp()}] Loaded {len(queries)} queries | source={args.source} | "
          f"per-query={args.per_query} | batch={args.batch_size}", flush=True)
    print(f"[{_stamp()}] Output folder: {os.path.abspath(args.out_dir)}", flush=True)

    result = app.run_batch(
        queries,
        source=args.source,
        per_query=args.per_query,
        batch_size=args.batch_size,
        out_dir=args.out_dir,
        services=args.services,
        delay=args.delay,
        save_db=args.save_db,
        progress=_progress,
    )

    if args.save_db:
        print(f"[{_stamp()}] CRM save: {result['saved']}", flush=True)
    print("[" + _stamp() + "] " + "=" * 56, flush=True)
    print(f"[{_stamp()}] DONE. {result['total']} unique leads across {len(result['written'])} CSV file(s).", flush=True)
    for path in result["written"]:
        print(f"[{_stamp()}]    - {path}", flush=True)
    if not result["written"]:
        print(f"[{_stamp()}]    (No leads written. Check the source/credentials, or try --source osm.)", flush=True)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\nInterrupted.")
