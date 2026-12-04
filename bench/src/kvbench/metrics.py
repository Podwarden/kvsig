"""Per-policy summaries of request records and the pass/fail verdict against the owner's bar."""

from __future__ import annotations

from collections import defaultdict

import numpy as np

from kvbench.sim import Record

REASONS = ("policy", "miss", "overload", "no_ids", "no_tokens")
AFFINITY = ("KC", "KP")
PLACES = 12  # derived quantities are rounded here, so float noise (0.35 - 0.20) cannot fail a
# threshold hit exactly, while anything visibly below it (1e-9 and up) still fails


def _p(values: list[float], q: float) -> float | None:
    return float(np.percentile(values, q)) if values else None


def _summarize_one(rs: list[Record], n_replicas: int | None) -> dict:
    cached = [r for r in rs if r.cached_tokens is not None]
    prompt_sum = sum(r.prompt_tokens for r in cached)
    cached_sum = sum(r.cached_tokens for r in cached)  # type: ignore[misc]
    ttft = [r.ttft_s for r in rs if r.ttft_s is not None]
    per_replica: dict[int, int] = defaultdict(int)
    for r in rs:
        per_replica[r.replica] += r.prompt_tokens
    if n_replicas is None:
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
        "cost_requests": sum(r.error is None and r.cost_usd is not None for r in rs),
        # (session, turn, cost) of every successful costed request: part 3 compares arms on
        # the pairs that succeeded in both
        "cost_pairs": [
            [r.session, r.turn, r.cost_usd]
            for r in rs
            if r.error is None and r.cost_usd is not None
        ],
        "prediction_agreement": lo / hi if hi else None,
        "error": sum(r.error is not None for r in rs),
    }
    for reason in REASONS:
        out[reason] = sum(r.reason == reason for r in rs)
    return out


def summarize(records: list[Record], n_replicas: int | None = None) -> dict[str, dict]:
    """One summary per policy name, in order of first appearance.

    `n_replicas` is the replica count of the setting; imbalance counts an idle replica as zero
    load. Without it the count falls back to the highest replica seen, which hides idle ones.
    """
    groups: dict[str, list[Record]] = defaultdict(list)
    for r in records:
        groups[r.policy].append(r)
    return {name: _summarize_one(rs, n_replicas) for name, rs in groups.items()}


def _not_run() -> dict:
    return {"status": "not run", "passed": False}


def _usable(summary: dict | None, policies: tuple[str, ...], fields: tuple[str, ...]) -> bool:
    """Every policy present with every field a number (None means no usable records)."""
    return bool(summary) and all(
        p in summary and all(summary[p].get(f) is not None for f in fields) for p in policies
    )


def _part1(part1: dict | None) -> dict:
    if not _usable(part1, ("RR", *AFFINITY), ("cached_share", "ttft_p50")):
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
    if not _usable(part2, ("RR", *AFFINITY), ("cached_share", "ttft_p50")):
        return _not_run()
    if part2["RR"]["ttft_p50"] == 0:
        return _not_run()
    rr = part2["RR"]
    per_policy = {}
    for p in AFFINITY:
        gain = part2[p]["cached_share"] - rr["cached_share"]
        ratio = part2[p]["ttft_p50"] / rr["ttft_p50"]
        per_policy[p] = {
            "share_gain": gain,
            "ttft_ratio": ratio,
            "passed": round(gain, PLACES) >= share_points
            and round(ratio, PLACES) <= round(1 - ttft_drop, PLACES),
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
    """KC-P vs RR-P cost over the (session, turn) pairs that succeeded in BOTH arms.

    An arm with more failures would otherwise total less; only the shared pairs are compared.
    "not comparable" only when no pair is shared.
    """
    if not _usable(part3, ("RR-P", "KC-P"), ("cost_usd", "cost_requests", "cost_pairs")):
        return _not_run()
    rr, kc = part3["RR-P"], part3["KC-P"]
    rr_cost = {(s, t): c for s, t, c in rr["cost_pairs"]}
    kc_cost = {(s, t): c for s, t, c in kc["cost_pairs"]}
    shared = rr_cost.keys() & kc_cost.keys()
    info = {
        "pairs_used": len(shared),
        "rr_p_pairs_dropped": len(rr_cost) - len(shared),
        "kc_p_pairs_dropped": len(kc_cost) - len(shared),
        "rr_p_errors": rr.get("error"),
        "kc_p_errors": kc.get("error"),
    }
    if not shared:
        return {"status": "not comparable", "passed": False, **info}
    rr_total = sum(rr_cost[k] for k in shared)
    kc_total = sum(kc_cost[k] for k in shared)
    passed = round(kc_total, PLACES) <= round((1 - cost_drop) * rr_total, PLACES)
    return {
        "status": "pass" if passed else "fail",
        "passed": passed,
        "kc_p_cost_usd": kc_total,
        "rr_p_cost_usd": rr_total,
        "cost_ratio": kc_total / rr_total if rr_total else None,
        **info,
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
