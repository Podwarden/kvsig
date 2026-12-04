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
        ]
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
        ]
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
        [rec(replica=0, prompt=300), rec(replica=1, prompt=100), rec(replica=1, prompt=100)]
    )
    # per-replica prompt tokens 300 and 200: max 300, mean 250
    assert out["RR"]["imbalance"] == pytest.approx(300 / 250)


def test_percentiles_cost_and_agreement():
    rs = [rec(ttft=t, cost_usd=0.5) for t in (1.0, 2.0, 3.0)]
    rs += [rec(ttft=None, cached=None, cost_usd=None, error="x")]
    rs[0].predicted_tokens, rs[0].cached_tokens = 80, 100
    rs[1].predicted_tokens, rs[1].cached_tokens = 100, 100
    out = summarize(rs)["RR"]
    assert out["ttft_p50"] == pytest.approx(2.0)
    assert out["route_us_p50"] == pytest.approx(5.0)
    assert out["cost_usd"] == pytest.approx(1.5)
    assert out["prediction_agreement"] == pytest.approx((80 + 100) / (100 + 100))


def s(share, ttft, cost=0.0):
    return {"cached_share": share, "ttft_p50": ttft, "cost_usd": cost}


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
        ((0.3499, 0.80), False),  # share just under
        ((0.35, 0.8001), False),  # ttft just over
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


@pytest.mark.parametrize("kc_cost,passed", [(0.8, True), (0.8001, False)])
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
