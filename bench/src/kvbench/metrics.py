"""Per-policy summaries of request records and the pass/fail verdict against the owner's bar."""

from __future__ import annotations

from collections import defaultdict

import numpy as np

from kvbench.sim import Record

REASONS = ("policy", "miss", "overload", "no_ids", "no_tokens")
AFFINITY = ("KC", "KP")
EPS = 1e-9  # a value exactly on a threshold passes despite float rounding


def _p(values: list[float], q: float) -> float | None:
    return float(np.percentile(values, q)) if values else None


def _summarize_one(rs: list[Record]) -> dict:
    cached = [r for r in rs if r.cached_tokens is not None]
    prompt_sum = sum(r.prompt_tokens for r in cached)
    cached_sum = sum(r.cached_tokens for r in cached)  # type: ignore[misc]
    ttft = [r.ttft_s for r in rs if r.ttft_s is not None]
    per_replica: dict[int, int] = defaultdict(int)
    for r in rs:
        per_replica[r.replica] += r.prompt_tokens
    n_replicas = max(per_replica) + 1 if per_replica else 0
    mean = sum(per_replica.values()) / n_replicas if n_replicas else 0
    costs = [r.cost_usd for r in rs if r.cost_usd is not None]
    both = [r for r in rs if r.cached_tokens is not None and r.predicted_tokens is not None]
    hi = sum(max(r.cached_tokens, r.predicted_tokens) for r in both)  # type: ignore[type-var]
    lo = sum(min(r.cached_tokens, r.predicted_tokens) for r in both)  # type: ignore[type-var]
    out = {
        "requests": len(rs),
        "cached_share": cached_sum / prompt_sum if prompt_sum else None,
        "recomputed_tokens": prompt_sum - cached_sum,
        "ttft_p50": _p(ttft, 50),
        "ttft_p95": _p(ttft, 95),
        "imbalance": max(per_replica.values()) / mean if mean else None,
        "route_us_p50": _p([r.route_us for r in rs], 50),
        "cost_usd": float(sum(costs)) if costs else None,
        "prediction_agreement": lo / hi if hi else None,
        "error": sum(r.error is not None for r in rs),
    }
    for reason in REASONS:
        out[reason] = sum(r.reason == reason for r in rs)
    return out


def summarize(records: list[Record]) -> dict[str, dict]:
    """One summary per policy name, in order of first appearance."""
    groups: dict[str, list[Record]] = defaultdict(list)
    for r in records:
        groups[r.policy].append(r)
    return {name: _summarize_one(rs) for name, rs in groups.items()}


def _not_run() -> dict:
    return {"status": "not run", "passed": False}


def _has(summary: dict | None, *names: str) -> bool:
    return bool(summary) and all(n in summary for n in names)


def _part1(part1: dict | None) -> dict:
    if not _has(part1, "RR", "KC", "KP"):
        return _not_run()
    rr = part1["RR"]
    share = max(part1[p]["cached_share"] for p in AFFINITY)
    ttft = min(part1[p]["ttft_p50"] for p in AFFINITY)
    passed = share > rr["cached_share"] and ttft < rr["ttft_p50"]
    return {
        "status": "pass" if passed else "fail",
        "passed": passed,
        "best_cached_share": share,
        "rr_cached_share": rr["cached_share"],
        "best_ttft_p50": ttft,
        "rr_ttft_p50": rr["ttft_p50"],
    }


def _part2(part2: dict | None, share_points: float, ttft_drop: float) -> dict:
    if not _has(part2, "RR", "KC", "KP"):
        return _not_run()
    rr = part2["RR"]
    per_policy = {}
    for p in AFFINITY:
        gain = part2[p]["cached_share"] - rr["cached_share"]
        ratio = part2[p]["ttft_p50"] / rr["ttft_p50"]
        per_policy[p] = {
            "share_gain": gain,
            "ttft_ratio": ratio,
            "passed": gain >= share_points - EPS and ratio <= 1 - ttft_drop + EPS,
        }
    # the policy with the larger share gain is the one reported when none passes
    winners = [p for p in AFFINITY if per_policy[p]["passed"]]
    chosen = winners[0] if winners else max(AFFINITY, key=lambda p: per_policy[p]["share_gain"])
    passed = bool(winners)
    return {
        "status": "pass" if passed else "fail",
        "passed": passed,
        "policy": chosen,
        "share_gain": per_policy[chosen]["share_gain"],
        "ttft_ratio": per_policy[chosen]["ttft_ratio"],
        "per_policy": per_policy,
    }


def _part3(part3: dict | None, cost_drop: float) -> dict:
    if not _has(part3, "RR-P", "KC-P"):
        return _not_run()
    rr, kc = part3["RR-P"]["cost_usd"], part3["KC-P"]["cost_usd"]
    if rr is None or kc is None:
        return _not_run()
    passed = kc <= (1 - cost_drop) * rr * (1 + EPS)
    return {
        "status": "pass" if passed else "fail",
        "passed": passed,
        "kc_p_cost_usd": kc,
        "rr_p_cost_usd": rr,
        "cost_ratio": kc / rr if rr else None,
    }


def bar(
    part2: dict | None,
    part3: dict | None,
    part1: dict | None,
    *,
    share_points: float = 0.15,
    ttft_drop: float = 0.20,
    cost_drop: float = 0.20,
) -> dict:
    """Verdict against the bar. Each argument maps policy name to a `summarize` entry.

    Part 1 (sim, committed setting): the best of KC/KP beats RR on cached share and on TTFT p50.
    Part 2 (live vLLM): one of KC/KP gains at least `share_points` of cached share over RR and
    has TTFT p50 at most (1 - `ttft_drop`) x RR's. Part 3 (OpenRouter, keys "RR-P" and "KC-P"):
    KC-P total cost at most (1 - `cost_drop`) x RR-P's. A missing part is "not run" and the bar
    is not met.
    """
    out = {
        "part1": _part1(part1),
        "part2": _part2(part2, share_points, ttft_drop),
        "part3": _part3(part3, cost_drop),
    }
    out["met"] = all(out[k]["passed"] for k in ("part1", "part2", "part3"))
    return out
