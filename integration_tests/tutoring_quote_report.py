"""Recompute quote-selection accuracy, observed costs and latency from the synthetic records."""

import argparse
import gzip
import json
from collections import Counter, defaultdict
from decimal import Decimal
from math import ceil
from pathlib import Path
from statistics import median

DEFAULT_RECORDS = (
    Path(__file__).resolve().parents[1]
    / "docs/experiments/tutoring-quote-openrouter-2026-12-08.json.gz"
)


def summarize(rows):
    calls = [r for r in rows if r["called"]]
    eligible = [r for r in rows if r["status"] != "early_exit"]
    valid = [r for r in calls if r["status"] == "ok" and r["schema_valid"]]
    known = [r for r in calls if r.get("cost_usd") is not None]
    cost = sum((Decimal(r["cost_usd"]) for r in known), Decimal(0))
    times = sorted(r["seconds"] for r in calls if r.get("seconds") is not None)
    negative = [r for r in rows if not r["targets_ids"]]
    valid_empty = sum(not r["selected_ids"] for r in valid if not r["targets_ids"])
    unit_cost = str(cost * 1000 / len(calls)) if calls and len(known) == len(calls) else None
    return {
        "planned": len(rows),
        "eligible": len(eligible),
        "early_exit": len(rows) - len(eligible),
        "skipped": len(eligible) - len(calls),
        "calls": len(calls),
        "statuses": dict(Counter(r["status"] for r in rows)),
        "valid": len(valid),
        "strict_model": sum(r["model"][2] for r in valid),
        "strict_teacher": sum(r["final"][2] for r in eligible),
        "strict_teacher_all_planned": sum(r["final"][2] for r in rows),
        "required_hit": sum(r["model"][0] for r in valid),
        "teacher_required_hit": sum(r["final"][0] for r in rows),
        "required_total": sum(len(r["targets_ids"]) for r in rows),
        "forbidden_selected": sum(r["model"][1] for r in valid),
        "teacher_forbidden_selected": sum(r["final"][1] for r in rows),
        "negative_planned": len(negative),
        "negative_early_exit": sum(r["status"] == "early_exit" for r in negative),
        "correct_model_abstentions": valid_empty,
        "correct_teacher_abstentions": sum(r["final"][2] for r in negative),
        "median_seconds": round(median(times), 3) if times else None,
        "p95_seconds": times[ceil(0.95 * len(times)) - 1] if times else None,
        "timed_calls": len(times),
        "known_cost_usd": str(cost),
        "requests_without_cost": len(calls) - len(known),
        "observed_usd_per_1000_calls": unit_cost,
        "unreconciled_reserve_usd": str(
            sum((Decimal(r.get("unreconciled_reserve_usd", "0")) for r in calls), Decimal(0))
        ),
        "finish_reasons": dict(Counter(r.get("finish_reason", "unreported") for r in calls)),
        "completion_tokens": sum(r["tokens"].get("completion_tokens", 0) for r in calls),
        "reasoning_tokens": sum(
            (r["tokens"].get("completion_tokens_details") or {}).get("reasoning_tokens") or 0
            for r in calls
        ),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--records", type=Path, default=DEFAULT_RECORDS)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--phase", help="Output one phase. Default: all phases separately.")
    selection.add_argument(
        "--combine",
        nargs="+",
        metavar="PHASE",
        help="Pool disjoint case batches with the same fixture, prompt and candidate limit.",
    )
    selection.add_argument(
        "--repeat-batches",
        nargs="+",
        metavar="PHASE",
        help="Pool deliberate repeat rounds on the same fixture. Each round counts as one attempt.",
    )
    args = parser.parse_args()
    with gzip.open(args.records, "rt", encoding="utf-8") as file:
        phases = json.load(file)["phases"]
    pooled = args.combine or args.repeat_batches
    chosen = pooled or ([args.phase] if args.phase else list(phases))
    if len(chosen) != len(set(chosen)):
        parser.error("A phase can be included only once.")
    if missing := set(chosen) - phases.keys():
        parser.error(f"Unknown phases {sorted(missing)}. Available: {', '.join(phases)}")
    if pooled:
        manifests = [phases[name]["manifest"] for name in chosen]
        for key in ("fixture_sha256", "prompt_sha256", "candidate_limit"):
            if len({m.get(key) for m in manifests}) != 1:
                parser.error(f"Combined batches must have the same {key}.")
        records = [r for name in chosen for r in phases[name]["records"]]
        identities = {(r["case"], r["model_id"], r["trial"]) for r in records}
        if args.combine and len(identities) != len(records):
            parser.error("Combined batches overlap in model, case and trial.")
        groups = {"+".join(chosen): records}
    else:
        groups = {name: phases[name]["records"] for name in chosen}
    report = {}
    for name, records in groups.items():
        by_model = defaultdict(list)
        for row in records:
            by_model[row["model_id"]].append(row)
        report[name] = {model: summarize(rows) for model, rows in by_model.items()}
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
