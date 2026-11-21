"""Read-only checkpoint/cost summary. No provider calls or curve smoothing."""

import argparse
import csv
from datetime import datetime, timezone
import json
from pathlib import Path


def price(model, date):
    if model == "gemini-3.8-flash":
        return (0.75, 0.075, 3.75)
    if model == "gemini-4-neon":
        return (3, 0.15, 15)
    if model == "gemini-4-hydrogen":
        return (1.5, 0.075, 7.5)
    if model in {"gemini-4-argon", "gemini-4-carbon"}:
        return (2, 0.1, 10) if date < "2026-12-01" else (4, 0.2, 20)
    raise ValueError("Add explicit verified pricing for model " + model)


def usage_from_wire(root):
    usage = dict(
        prompt_tokens=0,
        cached_input_tokens=0,
        output_tokens=0,
        thinking_tokens_already_in_output=0,
        unknown_output_reservations=0,
    )
    cost = 0.0
    for request in sorted(Path(root).glob("*/request.json")):
        folder = request.parent
        if (folder / "unknown.json").exists():
            usage["unknown_output_reservations"] += json.loads(
                (folder / "unknown.json").read_text()
            )["output_reservation"]
        if not (folder / "response.json").exists():
            continue
        response = json.loads((folder / "response.json").read_text())
        raw = response.get("usageMetadata", {})
        if not raw:
            continue
        inp = raw.get("promptTokenCount", 0)
        cache = raw.get("cachedContentTokenCount", 0)
        thought = raw.get("thoughtsTokenCount", 0)
        out = raw.get("candidatesTokenCount", 0) + thought
        assert 0 <= cache <= inp
        usage["prompt_tokens"] += inp
        usage["cached_input_tokens"] += cache
        usage["output_tokens"] += out
        usage["thinking_tokens_already_in_output"] += thought
        model = json.loads(request.read_text())["model"]
        stamp = json.loads((folder / "dispatch.json").read_text())["epoch_seconds"]
        rates = price(
            model, datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%d")
        )
        cost += ((inp - cache) * rates[0] + cache * rates[1] + out * rates[2]) / 1e6
    return usage, cost


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    run = args.run.resolve()
    config = json.loads((run / "config.json").read_text())
    rows = []
    past_games = 0.0
    reflections = 0.0
    billed = 0.0
    for summary in sorted(run.glob("epochs/epoch_*/summary.json")):
        value = json.loads(summary.read_text())
        epoch = summary.parent
        ref_usage, ref_cost = usage_from_wire(epoch / "reflection/wire")
        reflections += ref_cost
        current = 0.0
        tokens = 0
        thinking = 0
        unknown = ref_usage["unknown_output_reservations"]
        for folder in (epoch / "games").iterdir():
            usage, cost = usage_from_wire(folder / "wire")
            current += cost
            tokens += usage["output_tokens"]
            thinking += usage["thinking_tokens_already_in_output"]
            unknown += usage["unknown_output_reservations"]
        billed += current + ref_cost
        rows.append(
            dict(
                checkpoint=value["checkpoint"],
                smoke=config["smoke"],
                games=len(value["games"]),
                mean_score=value["mean_score"],
                median_score=value["median_score"],
                max_score=value["max_score"],
                mean_depth=value["mean_depth"],
                max_depth=value["max_depth"],
                learning_cost_usd=past_games + reflections,
                all_completed_compute_usd=billed,
                current_game_output_tokens_including_thinking=tokens,
                current_game_thinking_tokens_subset=thinking,
                unknown_output_reservations=unknown,
            )
        )
        past_games += current
    # A smoke can publish CP1 without evaluating CP1. Include that reflection's
    # wire cost in total spend, without inventing a CP1 score/curve point.
    all_usage = {}
    all_cost = 0.0
    for wire in run.glob("epochs/epoch_*/**/wire"):
        if "/feedback/" in str(wire) or "/validation_copy_" in str(wire):
            continue
        usage, cost = usage_from_wire(wire)
        all_cost += cost
        for key, val in usage.items():
            all_usage[key] = all_usage.get(key, 0) + val
    payload = dict(
        run=str(run),
        model=config["model"],
        smoke=config["smoke"],
        rows=rows,
        total_observed_cost_usd=all_cost,
        usage=all_usage,
        pricing_source="https://aistudio.google.com/docs/pricing",
        limitations=[
            "Usage-based list-price estimate, not an invoice.",
            "Thinking is already in output; unknown outcomes are separately reserved.",
            "Smoke has no production score or plasticity claim.",
        ],
    )
    print(json.dumps(payload, indent=2))
    if args.output:
        args.output.mkdir(parents=True, exist_ok=True)
        (args.output / "summary.json").write_text(json.dumps(payload, indent=2) + "\n")
        if rows:
            with (args.output / "checkpoints.csv").open("w") as f:
                writer = csv.DictWriter(f, fieldnames=list(rows[0]))
                writer.writeheader()
                writer.writerows(rows)


if __name__ == "__main__":
    main()
