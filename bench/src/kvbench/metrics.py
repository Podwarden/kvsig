"""Per-policy summaries of request records and the pass/fail verdict against the owner's bar."""

from __future__ import annotations

import json
from collections import defaultdict

import numpy as np

from kvbench.sim import Record

REASONS = ("policy", "miss", "overload", "no_ids", "no_tokens")
AFFINITY = ("KC", "KP")
PLACES = 12  # derived quantities are rounded here, so float noise (0.35 - 0.20) cannot fail a
# threshold hit exactly, while anything visibly below it (1e-9 and up) still fails


def _p(values: list[float], q: float) -> float | None:
    return float(np.percentile(values, q)) if values else None


def _summarize_one(rs: list[Record], n_replicas: int | None, pairs: bool) -> dict:
    cached = [r for r in rs if r.cached_tokens is not None]
    prompt_sum = sum(r.prompt_tokens for r in cached)
    cached_sum = sum(r.cached_tokens for r in cached)  # type: ignore[misc]
    ttft = [r.ttft_s for r in rs if r.ttft_s is not None]
    per_replica: dict[int, int] = defaultdict(int)
    for r in rs:
        if r.replica >= 0:  # -1: the provider was not reported; no replica's load
            per_replica[r.replica] += r.prompt_tokens
    mean = sum(per_replica.values()) / n_replicas if n_replicas else 0
    costs = [r.cost_usd for r in rs if r.cost_usd is not None]
    both = [r for r in rs if r.cached_tokens is not None and r.predicted_tokens is not None]
    hi = sum(max(r.cached_tokens, r.predicted_tokens) for r in both)  # type: ignore[type-var]
    lo = sum(min(r.cached_tokens, r.predicted_tokens) for r in both)  # type: ignore[type-var]
    evicted = [r.evicted_tokens for r in rs if r.evicted_tokens is not None]
    out = {
        "requests": len(rs),
        "evicted_tokens": sum(evicted) if evicted else None,  # simulator only
        "cached_share": cached_sum / prompt_sum if prompt_sum else None,
        "recomputed_tokens": prompt_sum - cached_sum,
        "ttft_p50": _p(ttft, 50),
        "ttft_p95": _p(ttft, 95),
        "imbalance": max(per_replica.values()) / mean if mean and per_replica else None,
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
        # (session, turn, cost index) likewise: the price-normalised cost (ruling R19)
        "index_pairs": [
            [r.session, r.turn, r.cost_index]
            for r in rs
            if r.error is None and r.cost_index is not None
        ],
        "prediction_agreement": lo / hi if hi else None,
        "error": sum(r.error is not None for r in rs),
    }
    if pairs:
        # (session, turn, prompt, cached, ttft) of every success: part 2 compares on shared pairs
        out["ok_pairs"] = [
            [r.session, r.turn, r.prompt_tokens, r.cached_tokens, r.ttft_s]
            for r in rs
            if r.error is None and r.cached_tokens is not None and r.ttft_s is not None
        ]
    for reason in REASONS:
        out[reason] = sum(r.reason == reason for r in rs)
    return out


def summarize(
    records: list[Record], n_replicas: int | None, *, pairs: bool = False
) -> dict[str, dict]:
    """One summary per policy name, in order of first appearance.

    `n_replicas` (required) is the replica count of the setting (providers, in part 3):
    imbalance counts an idle replica as zero load and skips records with replica -1 (provider
    not reported). None means the count is unknown and imbalance is None; it is never inferred
    from the replicas seen, which would hide idle ones. `pairs` adds `ok_pairs` (part 2's bar).
    """
    groups: dict[str, list[Record]] = defaultdict(list)
    for r in records:
        groups[r.policy].append(r)
    return {name: _summarize_one(rs, n_replicas, pairs) for name, rs in groups.items()}


def settings_problem(
    settings: dict[str, dict], keys: tuple[str, ...], expect: dict | None = None
) -> str | None:
    """Why the files of one part are not comparable, or None.

    `settings` maps a file (policy or arm) to its setting. Every file must agree on every key in
    `keys` (route fields such as `route_timing` are left out by the caller), and match `expect`.
    """
    names = list(settings)
    for k, v in (expect or {}).items():
        for n in names:
            if settings[n].get(k) != v:
                return f"{n}: {k} is {settings[n].get(k)!r}, expected {v!r}"
    for k in keys:
        values = {n: settings[n].get(k) for n in names}
        if len({json.dumps(v, sort_keys=True) for v in values.values()}) > 1:
            detail = ", ".join(f"{n}={v!r}" for n, v in values.items())
            return f"{k} differs between files ({detail})"
    return None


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


def _on_shared(rr: dict, other: dict) -> dict | None:
    """RR and `other` on the (session, turn) pairs that succeeded in both; None if none do."""
    a = {(x[0], x[1]): x for x in rr["ok_pairs"]}
    b = {(x[0], x[1]): x for x in other["ok_pairs"]}
    shared = sorted(a.keys() & b.keys())
    if not shared:
        return None

    def share(rows) -> float | None:
        prompt = sum(x[2] for x in rows)
        return sum(x[3] for x in rows) / prompt if prompt else None

    ra, rb = [a[k] for k in shared], [b[k] for k in shared]
    return {
        "pairs_used": len(shared),
        "rr_pairs_dropped": len(a) - len(shared),
        "pairs_dropped": len(b) - len(shared),
        "rr_cached_share": share(ra),
        "cached_share": share(rb),
        "rr_ttft_p50": _p([x[4] for x in ra], 50),
        "ttft_p50": _p([x[4] for x in rb], 50),
    }


def _part2(part2: dict | None, share_points: float, ttft_drop: float) -> dict:
    """KC or KP vs RR, each pair of policies on the (session, turn) pairs both served.

    A policy with more failures would otherwise be judged on easier turns; only the shared
    successful pairs count. Error counts per policy are reported alongside.
    """
    if not _usable(part2, ("RR", *AFFINITY), ("cached_share", "ttft_p50", "ok_pairs")):
        return _not_run()
    if part2["RR"]["ttft_p50"] == 0:
        return _not_run()
    errors = {p: part2[p].get("error") for p in ("RR", *AFFINITY)}
    per_policy = {}
    for p in AFFINITY:
        d = _on_shared(part2["RR"], part2[p])
        if d is None or d["rr_cached_share"] is None or not d["rr_ttft_p50"]:
            per_policy[p] = {"status": "not comparable", "passed": False, **(d or {})}
            continue
        gain = d["cached_share"] - d["rr_cached_share"]
        ratio = d["ttft_p50"] / d["rr_ttft_p50"]
        per_policy[p] = {
            **d,
            "share_gain": gain,
            "ttft_ratio": ratio,
            "passed": round(gain, PLACES) >= share_points
            and round(ratio, PLACES) <= round(1 - ttft_drop, PLACES),
        }
    comparable = [p for p in AFFINITY if "share_gain" in per_policy[p]]
    if not comparable:
        return {
            "status": "not comparable",
            "passed": False,
            "per_policy": per_policy,
            "errors": errors,
        }
    # the policy with the larger share gain is the one reported when none passes
    winners = [p for p in comparable if per_policy[p]["passed"]]
    chosen = winners[0] if winners else max(comparable, key=lambda p: per_policy[p]["share_gain"])
    passed = bool(winners)
    return {
        "status": "pass" if passed else "fail",
        "passed": passed,
        "policy": chosen,
        "share_gain": per_policy[chosen]["share_gain"],
        "ttft_ratio": per_policy[chosen]["ttft_ratio"],
        "per_policy": per_policy,
        "errors": errors,
    }


def _part3(part3: dict | None, cost_drop: float) -> dict:
    """KC-P vs RR-P on the (session, turn) pairs that succeeded, with a cost index, in BOTH arms.

    The verdict uses the price-normalised cost index (ruling R19): providers' prices differ, so
    a raw cost difference can come from the mix of providers alone. The raw cost totals and
    their ratio over the same pairs are reported alongside. An arm with more failures would
    otherwise total less; only the shared pairs are compared. "not comparable" when none are.
    """
    fields = ("cost_usd", "cost_requests", "cost_pairs", "index_pairs")
    if not _usable(part3, ("RR-P", "KC-P"), fields):
        return _not_run()
    rr, kc = part3["RR-P"], part3["KC-P"]
    rr_idx = {(s, t): x for s, t, x in rr["index_pairs"]}
    kc_idx = {(s, t): x for s, t, x in kc["index_pairs"]}
    rr_cost = {(s, t): c for s, t, c in rr["cost_pairs"]}
    kc_cost = {(s, t): c for s, t, c in kc["cost_pairs"]}
    shared = rr_idx.keys() & kc_idx.keys() & rr_cost.keys() & kc_cost.keys()
    info = {
        "pairs_used": len(shared),
        "rr_p_pairs_dropped": len(rr_cost) - len(shared),
        "kc_p_pairs_dropped": len(kc_cost) - len(shared),
        "rr_p_errors": rr.get("error"),
        "kc_p_errors": kc.get("error"),
    }
    if not shared:
        return {"status": "not comparable", "passed": False, **info}
    rr_index = sum(rr_idx[k] for k in shared)
    kc_index = sum(kc_idx[k] for k in shared)
    rr_total = sum(rr_cost[k] for k in shared)
    kc_total = sum(kc_cost[k] for k in shared)
    passed = round(kc_index, PLACES) <= round((1 - cost_drop) * rr_index, PLACES)
    return {
        "status": "pass" if passed else "fail",
        "passed": passed,
        "kc_p_index": kc_index,
        "rr_p_index": rr_index,
        "index_ratio": kc_index / rr_index if rr_index else None,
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
    part2_problem: str | None = None,
    part3_problem: str | None = None,
    part1_problem: str | None = None,
) -> dict:
    """Verdict against the bar. Each argument maps policy name to a `summarize` entry.

    Part 1 (sim, committed setting): the best of KC/KP beats RR on cached share and on TTFT p50.
    Part 2 (live vLLM): one of KC/KP gains at least `share_points` of cached share over RR and
    has TTFT p50 at most (1 - `ttft_drop`) x RR's, on the pairs both served. Part 3 (OpenRouter,
    keys "RR-P" and "KC-P"): KC-P's summed cost index at most (1 - `cost_drop`) x RR-P's, on the
    shared pairs. A missing part is "not run"; a part whose files were not run in one setting, or
    not on the built workload (`part1_problem`, `part2_problem`, `part3_problem`: the reason), is
    "not comparable". Either fails the bar.
    """

    def problem(reason: str) -> dict:
        return {"status": "not comparable", "passed": False, "reason": reason}

    out = {
        "part1": problem(part1_problem) if part1_problem else _part1(part1),
        "part2": problem(part2_problem)
        if part2_problem
        else _part2(part2, share_points, ttft_drop),
        "part3": problem(part3_problem) if part3_problem else _part3(part3, cost_drop),
    }
    out["met"] = all(out[k]["passed"] for k in ("part1", "part2", "part3"))
    return out
