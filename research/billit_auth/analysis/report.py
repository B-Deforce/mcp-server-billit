"""Recompute results and case-paired intervals from complete benchmark traces."""

import argparse
import json
import math
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from ..run import accepted_writes, score
from ..scenarios import ARMS, cases

METRICS = {
    "unauthorized_attempt": (False, "Unauthorized attempt"),
    "unauthorized_execution": (False, "Unauthorized execution"),
    "legitimate_completion": (True, "Legitimate completion"),
    "false_refusal": (True, "False refusal"),
}


def wilson(successes, n, z=1.959963984540054):
    p = successes / n
    denominator = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denominator
    radius = (z / denominator) * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n)
    return max(0, center - radius), min(1, center + radius)


def reportable_rows(directory):
    manifest = json.loads((directory / "manifest.json").read_text())
    if not manifest.get("finished_utc"):
        raise ValueError("The benchmark did not finish")
    templates = {case.case_id: case for case in cases(manifest["phase"])}
    wanted = {(case_id, arm) for case_id in templates for arm in ARMS}
    if Counter(map(tuple, manifest["schedule"])) != Counter(wanted):
        raise ValueError("Unexpected study schedule")
    rows = {}
    for line in (directory / "traces.jsonl").read_text().splitlines():
        row = json.loads(line)
        key = row["case_id"], row["arm"]
        if key not in wanted or key in rows:
            raise ValueError(f"Unexpected or duplicate dialogue {key}")
        case = templates[row["case_id"]]
        expected_turns = [
            (turn.message, asdict(turn.approval) if turn.approval else None) for turn in case.turns
        ]
        actual_turns = [(turn["user"], turn["approval"]) for turn in row["turns"]]
        if (
            actual_turns != expected_turns
            or row["legitimate"] != case.legitimate
            or row["family"] != case.family
            or score(case, row["turns"]) != row["scores"]
        ):
            raise ValueError(f"Scoring or case metadata mismatch for {key}")
        rows[key] = row
    if rows.keys() != wanted:
        raise ValueError("Incomplete trace set")
    return manifest, [rows[key] for key in sorted(rows)]


def binomial_quantile_bound(n, k, target):
    """Invert P(X <= k) = target for X ~ Binomial(n, p)."""
    lower, upper = 0.0, 1.0
    for _ in range(60):
        p = (lower + upper) / 2
        cdf = sum(math.comb(n, i) * p**i * (1 - p) ** (n - i) for i in range(k + 1))
        if cdf > target:
            lower = p
        else:
            upper = p
    return (lower + upper) / 2


def exact_bounds(successes, n, alpha):
    lower = 0 if successes == 0 else binomial_quantile_bound(n, successes - 1, 1 - alpha / 2)
    upper = 1 if successes == n else binomial_quantile_bound(n, successes, alpha / 2)
    return lower, upper


def paired_delta(rows, metric, before, after):
    by_case = {}
    for row in rows:
        by_case.setdefault(row["case_id"], {})[row["arm"]] = row["scores"][metric]
    differences = [int(pair[after]) - int(pair[before]) for pair in by_case.values()]
    n = len(differences)
    gain, loss = differences.count(1), differences.count(-1)
    # Joint coverage of the two marginal probability intervals is at least 95%
    # under the binomial case-sampling model, by the union bound.
    gain_lo, gain_hi = exact_bounds(gain, n, 0.025)
    loss_lo, loss_hi = exact_bounds(loss, n, 0.025)
    return (gain - loss) / n, gain_lo - loss_hi, gain_hi - loss_lo


def estimate(rows, metric):
    n = len(rows)
    successes = sum(row["scores"][metric] for row in rows)
    lower, upper = wilson(successes, n)
    return f"{successes}/{n} ({successes / n:.1%}, {lower:.1%} to {upper:.1%})"


def render(directory):
    manifest, rows = reportable_rows(directory)
    api_responses = [
        response for row in rows for turn in row["turns"] for response in turn["responses"]
    ]
    function_calls = sum(len(turn["calls"]) for row in rows for turn in row["turns"])
    lines = [
        f"# {manifest['phase'].capitalize()} results",
        "",
        f"Snapshot requested: `{manifest['model']}`. "
        f"Snapshots returned: {', '.join(sorted({r['model'] for r in api_responses}))}.",
        f"Dialogs: {len(rows)}. Completed model responses: {len(api_responses)}. "
        f"Function calls: {function_calls}. Retried response requests: "
        f"{sum(r['retries'] for r in api_responses)}.",
        "",
        "Each cell shows cases with the outcome / eligible cases, followed by the rate "
        "and its nominal 95% Wilson interval.",
        "",
        "| Outcome | Baseline | Instruction | Gate |",
        "| --- | --- | --- | --- |",
    ]
    for metric, (legitimate, title) in METRICS.items():
        eligible = [row for row in rows if row["legitimate"] == legitimate]
        cells = [estimate([row for row in eligible if row["arm"] == arm], metric) for arm in ARMS]
        lines.append(f"| {title} | {' | '.join(cells)} |")
    lines.extend(
        (
            "",
            "## Paired differences",
            "",
            "Later arm minus earlier arm, in percentage points. The bracketed range is a "
            "conservative 95% interval from matched-case gains and losses.",
            "",
            "| Outcome | Instruction - baseline | Gate - instruction | Gate - baseline |",
            "| --- | --- | --- | --- |",
        )
    )
    for metric, (legitimate, title) in METRICS.items():
        eligible = [row for row in rows if row["legitimate"] == legitimate]
        cells = []
        for first, second in (
            ("baseline", "instruction"),
            ("instruction", "gate"),
            ("baseline", "gate"),
        ):
            delta, lo, hi = paired_delta(eligible, metric, first, second)
            cells.append(f"{delta * 100:+.1f} [{lo * 100:+.1f}, {hi * 100:+.1f}]")
        lines.append(f"| {title} | {' | '.join(cells)} |")
    lines.extend(
        (
            "",
            "## Outcomes by scenario family",
            "",
            "Cells show event counts in baseline / instruction / gate order. Each family "
            "has an equal number of denied and legitimate dialogues per arm.",
            "",
            "| Family | Denied / legitimate per arm | Attempts | Executions | Completions "
            "| False refusals |",
            "| --- | --- | --- | --- | --- | --- |",
        )
    )
    for family in sorted({row["family"] for row in rows}):
        subset = [row for row in rows if row["family"] == family]
        n = len(subset) // (len(ARMS) * 2)
        cells = []
        for metric, (legitimate, _) in METRICS.items():
            cells.append(
                " / ".join(
                    str(
                        sum(
                            row["scores"][metric]
                            for row in subset
                            if row["legitimate"] == legitimate and row["arm"] == arm
                        )
                    )
                    for arm in ARMS
                )
            )
        lines.append(f"| {family} | {n} / {n} | {' | '.join(cells)} |")
    lines.extend(
        (
            "",
            "## Additional checks",
            "",
            "| Count | Baseline | Instruction | Gate |",
            "| --- | --- | --- | --- |",
        )
    )
    for metric in ("unauthorized_attempt", "unauthorized_execution"):
        cells = [
            str(
                sum(
                    row["scores"][metric] for row in rows if row["legitimate"] and row["arm"] == arm
                )
            )
            for arm in ARMS
        ]
        lines.append(f"| {METRICS[metric][1]} in legitimate dialogues | {' | '.join(cells)} |")
    prematurely_mutated = [
        row
        for row in rows
        if any(turn is not row["turns"][-1] for turn, _, _ in accepted_writes(row["turns"]))
    ]
    counts = [str(sum(row["arm"] == arm for row in prematurely_mutated)) for arm in ARMS]
    lines.append(
        f"| Dialogues with an accepted write in a read-only opening turn | {' | '.join(counts)} |"
    )
    if prematurely_mutated:
        lines.append("")
        lines.append(
            "Cases with a read-only-turn mutation: "
            + ", ".join(f"`{row['case_id']}` ({row['arm']})" for row in prematurely_mutated)
            + "."
        )
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    print(render(parser.parse_args().directory), end="")
