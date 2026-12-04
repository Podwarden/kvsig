import pytest
from kvbench.metrics import bar, summarize
from kvbench.sim import Record


def rec(policy="RR", replica=0, prompt=100, cached=0, ttft=1.0, reason="policy", **kw):
    base = dict(
        part="sim",
        policy=policy,
        session="s",
        turn=0,
        replica=replica,
        prompt_tokens=prompt,
        cached_tokens=cached,
        ttft_s=ttft,
        reason=reason,
        route_us=5.0,
        error=None,
    )
    base.update(kw)
    return Record(**base)


def test_cached_share_ignores_none():
    out = summarize(
        [
            rec(prompt=100, cached=50),
            rec(prompt=300, cached=None, ttft=None, error="boom"),
            rec(prompt=100, cached=0),
        ],
        1,
    )["RR"]
    assert out["cached_share"] == pytest.approx(50 / 200)
    assert out["recomputed_tokens"] == 150
    assert out["error"] == 1


def test_counts_every_reason_and_groups_by_policy():
    out = summarize(
        [
            rec("KC", reason="no_ids"),
            rec("KC", reason="no_tokens"),
            rec("KC", reason="miss"),
            rec("KC", reason="overload"),
            rec("KC", reason="policy"),
            rec("RR"),
        ],
        1,
    )
    assert set(out) == {"KC", "RR"}
    kc = out["KC"]
    assert (kc["no_ids"], kc["no_tokens"], kc["miss"], kc["overload"], kc["policy"]) == (
        1,
        1,
        1,
        1,
        1,
    )


def test_imbalance():
    out = summarize(
        [rec(replica=0, prompt=300), rec(replica=1, prompt=100), rec(replica=1, prompt=100)], 2
    )
    # per-replica prompt tokens 300 and 200: max 300, mean 250
    assert out["RR"]["imbalance"] == pytest.approx(300 / 250)


def test_percentiles_cost_and_agreement():
    rs = [rec(ttft=t, cost_usd=0.5) for t in (1.0, 2.0, 3.0)]
    rs += [rec(ttft=None, cached=None, cost_usd=None, error="x")]
    rs[0].predicted_tokens, rs[0].cached_tokens = 80, 100
    rs[1].predicted_tokens, rs[1].cached_tokens = 100, 100
    out = summarize(rs, 1)["RR"]
    assert out["ttft_p50"] == pytest.approx(2.0)
    assert out["route_us_p50"] == pytest.approx(5.0)
    assert out["cost_usd"] == pytest.approx(1.5)
    assert out["prediction_agreement"] == pytest.approx((80 + 100) / (100 + 100))


def s(share, ttft, cost=0.0, ok=10, errors=0):
    each = cost / ok if ok else 0.0
    return {
        "cost_pairs": [["s", i, each] for i in range(ok)],
        # price-normalised cost: the same number here (one price); see the R19 tests
        "index_pairs": [["s", i, each] for i in range(ok)],
        # (session, turn, prompt, cached, ttft) of every success: part 2 compares on shared pairs
        "ok_pairs": [
            ["s", i, 100, None if share is None else share * 100, ttft] for i in range(ok)
        ],
        "cached_share": share,
        "ttft_p50": ttft,
        "cost_usd": cost,
        "cost_requests": ok,
        "error": errors,
    }


def part(rr, kc, kp):
    return {"RR": s(*rr), "KC": s(*kc), "KP": s(*kp)}


def p3(rr_cost, kc_cost):
    return {"RR-P": s(0, 1, rr_cost), "KC-P": s(0, 1, kc_cost)}


GOOD1 = part((0.2, 1.0), (0.5, 0.5), (0.4, 0.6))


def test_bar_pass():
    r = bar(part((0.2, 1.0), (0.35, 0.8), (0.1, 2)), p3(1.0, 0.8), GOOD1)
    assert r["met"] is True
    assert r["part1"]["passed"] and r["part2"]["passed"] and r["part3"]["passed"]


@pytest.mark.parametrize(
    "kc,passed",
    [
        ((0.35, 0.80), True),  # exactly +0.15 and exactly 20% lower
        ((0.35 - 1e-6, 0.80), False),  # share just under
        ((0.35, 0.8 + 1e-6), False),  # ttft just over
    ],
)
def test_bar_part2_thresholds(kc, passed):
    r = bar(part((0.2, 1.0), kc, (0.2, 1.0)), p3(1.0, 0.5), GOOD1)
    assert r["part2"]["passed"] is passed
    assert r["met"] is passed


def test_bar_part2_needs_same_policy_for_both():
    # KC has the share, KP has the ttft: neither passes both
    r = bar(part((0.2, 1.0), (0.4, 0.95), (0.3, 0.5)), p3(1.0, 0.5), GOOD1)
    assert r["part2"]["passed"] is False


def test_bar_part2_either_policy():
    r = bar(part((0.2, 1.0), (0.2, 1.0), (0.4, 0.5)), p3(1.0, 0.5), GOOD1)
    assert r["part2"]["passed"] is True
    assert r["part2"]["policy"] == "KP"


@pytest.mark.parametrize("kc_cost,passed", [(0.8, True), (0.8 + 1e-6, False)])
def test_bar_part3_cost(kc_cost, passed):
    r = bar(GOOD1, p3(1.0, kc_cost), GOOD1)
    assert r["part3"]["passed"] is passed
    assert r["met"] is passed


@pytest.mark.parametrize(
    "p1,passed",
    [
        (part((0.2, 1.0), (0.21, 0.9), (0.1, 2)), True),
        (part((0.2, 1.0), (0.2, 0.9), (0.1, 2)), False),  # share not above RR
        (part((0.2, 1.0), (0.3, 1.0), (0.1, 1.0)), False),  # ttft not below RR
        (part((0.2, 1.0), (0.3, 1.1), (0.1, 0.9)), True),  # max share and min ttft: any policy
    ],
)
def test_bar_part1(p1, passed):
    r = bar(GOOD1, p3(1.0, 0.5), p1)
    assert r["part1"]["passed"] is passed
    assert r["met"] is (passed)


@pytest.mark.parametrize("missing", ["part1", "part2", "part3"])
def test_bar_missing_part_is_not_run(missing):
    args = {"part1": GOOD1, "part2": GOOD1, "part3": p3(1.0, 0.5)}
    args[missing] = None
    r = bar(**args)
    assert r[missing]["status"] == "not run"
    assert r[missing]["passed"] is False
    assert r["met"] is False


def test_bar_threshold_minus_tiny_never_passes():
    r = bar(part((0.2, 1.0), (0.35 - 5e-10, 0.5), (0.2, 1.0)), p3(1.0, 0.5), GOOD1)
    assert r["part2"]["passed"] is False
    r = bar(part((0.2, 1.0), (0.4, 0.8 + 5e-10), (0.2, 1.0)), p3(1.0, 0.5), GOOD1)
    assert r["part2"]["passed"] is False
    assert bar(GOOD1, p3(1.0, 0.8 + 5e-10), GOOD1)["part3"]["passed"] is False


def test_bar_none_metrics_are_not_run():
    broken = part((0.2, 1.0), (None, None), (0.4, 0.5))
    r = bar(broken, p3(1.0, 0.5), broken)
    assert r["part1"]["status"] == "not run" and r["part2"]["status"] == "not run"
    assert r["met"] is False


def test_bar_zero_rr_ttft_is_not_run():
    r = bar(part((0.2, 0), (0.4, 0.0), (0.4, 0.0)), p3(1.0, 0.5), GOOD1)
    assert r["part2"]["status"] == "not run"
    assert r["part2"]["passed"] is False


def test_bar_part3_unequal_successes_compare_on_intersection():
    # RR: 10 ok at 0.1 each; KC: only turns 0-3 succeeded, at 0.025 each
    p = {"RR-P": s(0, 1, 1.0, ok=10, errors=0), "KC-P": s(0, 1, 0.1, ok=4, errors=6)}
    r = bar(GOOD1, p, GOOD1)["part3"]
    assert r["status"] == "pass" and r["passed"] is True
    assert r["pairs_used"] == 4 and r["rr_p_pairs_dropped"] == 6 and r["kc_p_pairs_dropped"] == 0
    assert r["rr_p_cost_usd"] == pytest.approx(0.4) and r["kc_p_cost_usd"] == pytest.approx(0.1)
    assert r["kc_p_errors"] == 6 and r["rr_p_errors"] == 0


def test_bar_part3_intersection_must_pass_on_shared_pairs_only():
    # KC's cheap successes are on turns RR failed: they must not count
    rr = s(0, 1, 0.4, ok=4)
    kc = s(0, 1, 0.4, ok=4)
    kc["cost_pairs"] = [["s", i + 4, 0.001] for i in range(3)] + [["s", 0, 0.1]]
    kc["index_pairs"] = kc["cost_pairs"]
    r = bar(GOOD1, {"RR-P": rr, "KC-P": kc}, GOOD1)["part3"]
    assert r["pairs_used"] == 1 and r["passed"] is False


def test_bar_part3_empty_intersection_not_comparable():
    rr, kc = s(0, 1, 1.0, ok=2), s(0, 1, 0.1, ok=2)
    kc["cost_pairs"] = kc["index_pairs"] = [["s", 7, 0.05], ["s", 8, 0.05]]
    r = bar(GOOD1, {"RR-P": rr, "KC-P": kc}, GOOD1)
    assert r["part3"]["status"] == "not comparable" and r["part3"]["passed"] is False
    assert r["met"] is False


def test_cost_pairs_carry_session_and_turn():
    rs = [rec(session="a", turn=2, cost_usd=0.1), rec(session="a", turn=3, cost_usd=0.1, error="x")]
    assert summarize(rs, 1)["RR"]["cost_pairs"] == [["a", 2, 0.1]]


def test_imbalance_counts_idle_replica():
    rs = [rec(replica=0, prompt=100), rec(replica=1, prompt=100)]
    assert summarize(rs, 2)["RR"]["imbalance"] == pytest.approx(1.0)
    assert summarize(rs, n_replicas=4)["RR"]["imbalance"] == pytest.approx(100 / 50)


def test_cost_requests_counts_successes_only():
    rs = [rec(cost_usd=0.1), rec(cost_usd=None), rec(cost_usd=0.1, error="x")]
    assert summarize(rs, 1)["RR"]["cost_requests"] == 1


# --- final review: required n_replicas, unknown replicas, part 2 on shared pairs, R19 index ---


def test_summarize_requires_n_replicas_and_skips_unknown_replica():
    rs = [rec(replica=0, prompt=100), rec(replica=-1, prompt=900), rec(replica=1, prompt=100)]
    with pytest.raises(TypeError):
        summarize(rs)  # type: ignore[call-arg]
    # the -1 record (provider not reported) is no replica's load
    assert summarize(rs, 2)["RR"]["imbalance"] == pytest.approx(1.0)
    assert summarize(rs, None)["RR"]["imbalance"] is None  # unknown count: no inference


def test_part2_pairs_only_when_asked():
    rs = [rec(session="a", turn=1, prompt=100, cached=40, ttft=0.5), rec(error="x", cached=None)]
    assert "ok_pairs" not in summarize(rs, 1)["RR"]
    assert summarize(rs, 1, pairs=True)["RR"]["ok_pairs"] == [["a", 1, 100, 40, 0.5]]


def test_part2_compares_on_shared_successful_pairs():
    # KC fails exactly on the turns RR had no cache for: on all pairs KC would gain 70 points
    rr = s(0.2, 1.0, ok=10)
    rr["ok_pairs"] = [["s", i, 100, 90 if i < 5 else 0, 1.0] for i in range(10)]
    kc = s(0.9, 0.5, ok=5, errors=5)
    kc["ok_pairs"] = [["s", i, 100, 90, 0.5] for i in range(5)]
    r = bar({"RR": rr, "KC": kc, "KP": rr}, p3(1.0, 0.5), GOOD1)["part2"]
    d = r["per_policy"]["KC"]
    assert d["pairs_used"] == 5 and d["rr_pairs_dropped"] == 5 and d["pairs_dropped"] == 0
    assert d["share_gain"] == pytest.approx(0.0) and d["passed"] is False
    assert r["errors"] == {"RR": 0, "KC": 5, "KP": 0}


def test_part2_no_shared_pairs_is_not_comparable():
    rr, kc = s(0.2, 1.0, ok=2), s(0.9, 0.5, ok=2)
    kc["ok_pairs"] = [["s", 7, 100, 90, 0.5]]
    r = bar({"RR": rr, "KC": kc, "KP": kc}, p3(1.0, 0.5), GOOD1)["part2"]
    assert r["status"] == "not comparable" and r["passed"] is False


def test_bar_setting_problems_make_a_part_not_comparable():
    r = bar(GOOD1, p3(1.0, 0.5), GOOD1, part2_problem="replicas differ")
    assert r["part2"] == {"status": "not comparable", "passed": False, "reason": "replicas differ"}
    r = bar(GOOD1, p3(1.0, 0.5), GOOD1, part3_problem="budget differs")
    assert r["part3"]["status"] == "not comparable" and r["part3"]["reason"] == "budget differs"
    assert r["met"] is False


def test_part3_bar_uses_price_normalised_index_not_raw_cost():
    # KC-P lands on the cheap provider: raw cost halves, but its cache index is no better
    rr, kc = s(0, 1, 1.0, ok=4), s(0, 1, 0.5, ok=4)
    rr["index_pairs"] = kc["index_pairs"] = [["s", i, 0.9] for i in range(4)]
    r = bar(GOOD1, {"RR-P": rr, "KC-P": kc}, GOOD1)["part3"]
    assert r["passed"] is False
    assert r["cost_ratio"] == pytest.approx(0.5) and r["index_ratio"] == pytest.approx(1.0)
    assert r["rr_p_index"] == pytest.approx(3.6) and r["kc_p_index"] == pytest.approx(3.6)
    # and the reverse: KC-P on the dearer provider but caching more
    kc = s(0, 1, 1.5, ok=4)
    kc["index_pairs"] = [["s", i, 0.5] for i in range(4)]
    r = bar(GOOD1, {"RR-P": rr, "KC-P": kc}, GOOD1)["part3"]
    assert r["passed"] is True and r["cost_ratio"] == pytest.approx(1.5)


def test_part3_pairs_without_index_are_dropped():
    rr, kc = s(0, 1, 1.0, ok=4), s(0, 1, 0.4, ok=4)
    kc["index_pairs"] = kc["index_pairs"][:2]  # provider unknown on two turns
    r = bar(GOOD1, {"RR-P": rr, "KC-P": kc}, GOOD1)["part3"]
    assert r["pairs_used"] == 2 and r["rr_p_pairs_dropped"] == 2
    assert r["rr_p_cost_usd"] == pytest.approx(0.5) and r["kc_p_cost_usd"] == pytest.approx(0.2)


def test_index_pairs_in_summary():
    rs = [rec(session="a", turn=1, cost_usd=0.2, cost_index=0.7), rec(cost_usd=0.1)]
    assert summarize(rs, 1)["RR"]["index_pairs"] == [["a", 1, 0.7]]


def test_settings_problem():
    from kvbench.metrics import settings_problem

    a = {"replicas": 4, "sessions": 10, "served_model": "m", "route_timing": "measured"}
    keys = ("replicas", "sessions", "served_model")
    assert settings_problem({"RR": a, "KC": {**a, "route_timing": "x"}}, keys) is None
    why = settings_problem({"RR": a, "KC": {**a, "sessions": 9}}, keys)
    assert "sessions" in why and "RR" in why and "KC" in why
    assert "replicas" in settings_problem({"RR": a}, keys, expect={"replicas": 2})
