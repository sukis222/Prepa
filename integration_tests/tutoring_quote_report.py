"""Recompute the observed quote-selection results from the included synthetic OpenRouter records."""

import argparse
import gzip
import json
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from statistics import median

DEFAULT_RECORDS = (
    Path(__file__).resolve().parents[1]
    / "docs/experiments/tutoring-quote-openrouter-2026-12-08.json.gz"
)


def summarize(rows):
    calls = [r for r in rows if r["called"]]
    eligible = [r for r in rows if r["status"] != "early_exit"]
    known = [r for r in calls if r.get("cost_usd") is not None]
    cost = sum((Decimal(r["cost_usd"]) for r in known), Decimal(0))
    times = [r["seconds"] for r in calls if r.get("seconds") is not None]
    return {
        "eligible": len(eligible),
        "calls": len(calls),
        "valid": sum(r["status"] == "ok" and r["schema_valid"] for r in calls),
        "strict_model": sum(r["model"][2] for r in eligible),
        "strict_teacher": sum(r["final"][2] for r in eligible),
        "required_hit": sum(r["model"][0] for r in eligible if r["status"] == "ok"),
        "required_total": sum(len(r["targets_ids"]) for r in eligible),
        "forbidden_selected": sum(r["model"][1] for r in eligible if r["status"] == "ok"),
        "median_seconds": round(median(times), 3) if times else None,
        "known_cost_usd": str(cost),
        "requests_without_cost": len(calls) - len(known),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--records", type=Path, default=DEFAULT_RECORDS)
    parser.add_argument("--phase", help="Output one phase; otherwise output all phases")
    args = parser.parse_args()
    with gzip.open(args.records, "rt", encoding="utf-8") as file:
        phases = json.load(file)["phases"]
    if args.phase and args.phase not in phases:
        parser.error("Unknown phase. Available: " + ", ".join(phases))
    for phase, info in phases.items():
        if args.phase and args.phase != phase:
            continue
        by_model = defaultdict(list)
        for row in info["records"]:
            by_model[row["model_id"]].append(row)
        print(json.dumps({phase: {m: summarize(rows) for m, rows in by_model.items()}}, indent=2))


if __name__ == "__main__":
    main()
