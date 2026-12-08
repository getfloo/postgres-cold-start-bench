#!/usr/bin/env python3
"""Summarize results.jsonl: p50/p95/min/max/n of total (ms, DNS excluded) per client, engine, case.

Percentiles are nearest-rank on the kept tries (with n <= 20, p95 is the max or next to it).
Cold cases keep only tries proven cold (`cold` true); the rest are counted as dropped.
"""

from __future__ import annotations

import json
import math
import sys
from collections import defaultdict

PHASES = ["tcp", "sslreq", "tls", "first", "auth", "query"]
ORDER = ["warm", "cold-short", "long", "held"]


def rank(values: list[float], p: float) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(p / 100 * len(ordered)) - 1)]


def main(path: str) -> None:
    rows = [json.loads(line) for line in open(path) if line.strip()]
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for row in rows:
        if row.get("case") in ORDER:
            groups[(row["client"], row["engine"], row["case"])].append(row)

    print("| client | engine | case | n kept | dropped (not cold) | errors | p50 | p95 | min | max |")
    print("|---|---|---|---|---|---|---|---|---|---|")
    phase_lines = []
    for key in sorted(groups, key=lambda k: (k[0], ORDER.index(k[2]), k[1])):
        client, engine, case = key
        tries = groups[key]
        errors = [t for t in tries if t.get("error") or t.get("dropped")]
        if case == "held":
            field = "query"
            kept = [t for t in tries if not t.get("dropped") and "query" in t and t.get("cold") is True]  # proven slept
        else:
            field = "total"
            ok = [t for t in tries if "total" in t]
            kept = ok if case == "warm" else [t for t in ok if t.get("cold") is True]
        dropped = 0 if case in ("warm", "held") else len([t for t in tries if "total" in t]) - len(kept)
        values = [t[field] for t in kept]
        if values:
            stats = " | ".join(f"{v:.0f}" for v in (rank(values, 50), rank(values, 95), min(values), max(values)))
        else:
            stats = "- | - | - | -"
        print(f"| {client} | {engine} | {case} | {len(values)} | {dropped} | {len(errors)} | {stats} |")
        if case != "held" and kept:
            medians = " | ".join(f"{rank([t[p] for t in kept], 50):.0f}" for p in PHASES)
            dns = rank([t["dns"] for t in kept], 50)
            phase_lines.append(f"| {client} | {engine} | {case} | {dns:.1f} | {medians} |")

    print("\nMedian phase breakdown (ms; DNS shown apart, not in totals):\n")
    print("| client | engine | case | dns | " + " | ".join(PHASES) + " |")
    print("|---|---|---|---|" + "---|" * len(PHASES))
    print("\n".join(phase_lines))

    held = [r for r in rows if r.get("case") == "held"]
    if held:
        print("\nHeld connection detail:\n")
        for engine in sorted({r["engine"] for r in held}):
            mine = [r for r in held if r["engine"] == engine]
            drops = sum(1 for r in mine if r.get("dropped"))
            same = sum(1 for r in mine if r.get("postmaster_same"))
            states = sorted({str(r.get("state_before")) for r in mine})
            print(f"- {engine}: {len(mine)} tries, {drops} dropped, postmaster unchanged on {same}, states before: {states}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "results.jsonl")
