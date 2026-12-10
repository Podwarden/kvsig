import json
from pathlib import Path

from kvbench import cli

CONFIG = Path(__file__).parent.parent / "config" / "v1.json"
CELL = cli.cell_name(json.loads(CONFIG.read_text())["committed"])


def rec(
    part, policy, i, prompt, cached, ttft, replica=0, reason="policy", error=None, cost=None,
    cost_index=None,
):  # fmt: skip
    return {
        "part": part, "policy": policy, "session": f"s{i}", "turn": i, "replica": replica,
        "prompt_tokens": prompt, "cached_tokens": cached, "ttft_s": ttft, "reason": reason,
        "route_us": 5.0, "error": error, "cost_usd": cost, "predicted_tokens": None,
        "cost_index": cost_index,
    }  # fmt: skip


PRICES = {
    "ProvA": {"prompt": 1e-4, "cache_read": 2e-5},
    "ProvB": {"prompt": 1e-4, "cache_read": None},
}


def write(path, rows, setting):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps({**r, "setting": setting}) + "\n" for r in rows))


def setup(tmp_path, *, part2=True, part3=True, timing=True):
    cfg = json.loads(CONFIG.read_text())
    cfg["service"] = {"a": 0.05, "b": 0.0004, "c": 0.03}
    cfg_path = tmp_path / "v1.json"
    cfg_path.write_text(json.dumps(cfg))
    res = tmp_path / "res" / "v1"
    sim_set = {**cfg["committed"], "replicas": 4, "route_timing": "precomputed"}
    rows = []
    for pol, cached, ttft in (("RR", 100, 2.0), ("KC", 800, 1.0), ("KP", 700, 1.1)):
        rows += [rec("sim", pol, i, 1000, cached, ttft, replica=i % 4) for i in range(4)]
    rows.append(rec("sim", "TOK", 9, 1000, 900, 0.9, reason="no_ids"))
    write(res / "part1" / f"{CELL}.jsonl", rows, sim_set)
    other = {**sim_set, "replicas": 2, "cache": "small"}
    write(res / "part1" / "r2_small_high_fixed_g2.0.jsonl", rows[:4], other)
    if timing:
        timed = [{**r, "route_us": 7.0} for r in rows]
        write(
            res / "part1-timing" / f"{CELL}.jsonl", timed, {**sim_set, "route_timing": "measured"}
        )
    live = {
        "replicas": 4,
        "route_timing": "measured",
        "sessions": 9,
        "policy_order": ["RR", "KC", "KP"],
    }
    if part2:
        for pol, cached, ttft in (("RR", 100, 2.0), ("KC", 800, 1.0), ("KP", 700, 1.1)):
            rows = [rec("part2", pol, i, 1000, cached, ttft, replica=i % 4) for i in range(4)]
            rows.append(rec("part2", pol, 8, 1000, None, None, error="500"))
            write(res / "part2" / f"{pol}.jsonl", rows, live)
    if part3:
        for arm, cost in (("RR-P", 0.10), ("KC-P", 0.05), ("OR", 0.08), ("OR-K", 0.07)):
            arm_set = {"providers": ["ProvA", "ProvB"], "model": "some/open-model"}
            arm_set.update(prices=PRICES, sessions=3, stop_usd=45.0, spend_before=1.0)
            arm_set["route_timing"] = "measured" if arm in ("RR-P", "KC-P") else "none"
            rows = [
                rec("part3", arm, i, 1000, 500 * (i % 2), 0.5 + i, replica=i % 2, cost=cost,
                    cost_index=cost / (1000 * 1e-4))
                for i in range(3)
            ]  # fmt: skip
            write(res / "part3" / f"{arm}.jsonl", rows, arm_set)
    out = tmp_path / "REPORT-v1.md"
    base = ["--config", str(cfg_path), "--results-dir", str(tmp_path / "res"), "--out", str(out)]
    return base, out


def test_report_has_every_section_and_verdict(tmp_path):
    base, out = setup(tmp_path)
    assert cli.main(["report", *base]) == 0
    md = out.read_text()
    for heading in (
        "## Method",
        "## Config",
        "## Part 1 (simulation)",
        "## Part 2 (GPUs)",
        "## Part 3 (providers)",
        "## Bar",
        "## Caveats",
    ):
        assert heading in md
    assert "CC BY 4.0" in md and "35455389ab51" in md
    assert "Part 1 (simulation)" in md and "Part 2 (GPUs)" in md and "Part 3 (providers)" in md
    # part 1 committed cell: KC share 80% vs RR 10%; routing time from the timing pass (7 us)
    assert "| RR | 4 | 10.0% | 3600 | 2.000 | 2.000 | 1.00 | 7.0 | 0 | 0 | 0 | 0 | 0 |" in md
    assert "| KC | 4 | 80.0% | 800 | 1.000 | 1.000 | 1.00 | 7.0 | 0 | 0 | 0 | 0 | 0 |" in md
    assert "| TOK | 1 | 90.0% | 100 | 0.900 | 0.900 | 4.00 | 7.0 | 1 | 0 | 0 | 0 | 0 |" in md
    # part 2: one error counted per policy, live routing time
    assert "| KC | 5 | 80.0% | 800 | 1.000 | 1.000 | 1.60 | 5.0 | 0 | 0 | 0 | 0 | 1 |" in md
    assert "Routing time is measured live." in md
    # part 2 bar rows: share gain 70 points, TTFT ratio 0.500
    assert "share gain 70.0 points; TTFT ratio 0.500; 4 shared pairs" in md
    # part 3: cost on the shared pairs, ratio 0.5, providers per arm; OR arms have no routing time
    assert "| KC-P | 3 | 0 | 0.150000 | 1.500 | n/a | 0 |" in md
    assert (
        "cost index KC-P 1.500 vs RR-P 3.000; ratio 0.500. Raw cost KC-P 0.150000 USD vs RR-P "
        "0.300000 USD; ratio 0.500. 3 pairs | pass |"
    ) in md
    assert "price-normalised cost index, not raw USD, because the providers' prices differ" in md
    assert "| ProvA | 100.0000 | 20.0000 |" in md and "| ProvB | 100.0000 | n/a |" in md
    assert "| RR-P | ProvA: 2, ProvB: 1 |" in md
    # part 3 per-arm TTFT left blank (providers differ); per-provider hits vs misses instead
    assert "| KC-P | 3 | 16.7% | 2500 |  |  | 1.33 | 5.0 |" in md
    assert "| OR | 3 | 16.7% | 2500 |  |  | 1.33 | n/a |" in md
    assert "TTFT columns are blank on purpose" in md
    # ProvA served turns 0 and 2 (misses, 0.5 s and 2.5 s), ProvB turn 1 (hit, 1.5 s); 4 arms
    assert "| ProvA | 0 | n/a | 8 | 1.500 |" in md and "| ProvB | 4 | 1.500 | 0 | n/a |" in md
    # scale from the settings, not hard-coded
    assert "One vLLM server per GPU (4 replicas, 9 sessions)" in md
    assert "(replicas 4, sessions 9" in md and "sessions 3." in md
    assert "Policies ran in this order: RR, KC, KP." in md
    assert "(2 providers, 3 sessions)" in md
    assert "4 shared pairs (0 dropped from RR, 0 from KC); errors RR 1, KC 1" in md
    assert "| Part 1 (simulation): best of KC/KP" in md and "| pass |" in md
    assert "met: **yes**" in md
    for caveat in (
        "single-lane",
        "serialized",
        "private traffic",
        "router's own history",
        "OpenRouter",
        "SGLang-style, from router history",
        "vLLM batches prefill chunks and may recompute it instead",
        "A 20-session provisional smoke (placeholder service constants) was run before config v1",
        "the TOK threshold (R20) was added after it, before any real run",
    ):
        assert caveat in md
    assert "upper bound" not in md
    assert "protren" not in md and "Users/" not in md


def test_report_marks_missing_parts_not_run_and_bar_not_met(tmp_path):
    base, out = setup(tmp_path, part2=False, part3=False)
    assert cli.main(["report", *base]) == 0
    md = out.read_text()
    assert md.count("not run") >= 4  # sections and bar rows
    assert "met: **no**" in md
    assert "no_ids" in md


def test_report_sweep_tables_and_routing_time_is_na_without_timing_pass(tmp_path):
    base, out = setup(tmp_path, timing=False)
    cli.main(["report", *base])
    md = out.read_text()
    assert "| 2 | small | high | 10.0% / 2.000 | n/a | n/a | n/a |" in md
    assert (
        "| 4 | medium | high | 10.0% / 2.000 | 80.0% / 1.000 | 70.0% / 1.100 | 90.0% / 0.900 |"
        in md
    )
    # the sweep cells carry precomputed routing time: shown as n/a, not as a number
    assert "| KC | 4 | 80.0% | 800 | 1.000 | 1.000 | 1.00 | n/a | 0 | 0 | 0 | 0 | 0 |" in md
    assert "| 7.0 |" not in md


def test_live_routing_time_note_follows_the_setting(tmp_path):
    base, out = setup(tmp_path)
    for f in (tmp_path / "res" / "v1" / "part2").glob("*.jsonl"):
        f.write_text(f.read_text().replace('"route_timing": "measured"', '"route_timing": "x"'))
    cli.main(["report", *base])
    md = out.read_text()
    assert "Routing time: n/a (not recorded for these results)." in md
    assert "| KC | 5 | 80.0% | 800 | 1.000 | 1.000 | 1.60 | n/a |" in md


def _rewrite(path, fn):
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    path.write_text("".join(json.dumps(fn(r)) + "\n" for r in rows))


def test_part2_files_from_different_settings_are_not_comparable(tmp_path):
    base, out = setup(tmp_path)
    kc = tmp_path / "res" / "v1" / "part2" / "KC.jsonl"
    _rewrite(kc, lambda r: {**r, "setting": {**r["setting"], "sessions": 5}})
    assert cli.main(["report", *base]) == 0
    md = out.read_text()
    assert "sessions differs between files" in md and "| not comparable |" in md
    assert "met: **no**" in md


def test_part2_at_another_replica_count_is_not_comparable(tmp_path):
    base, out = setup(tmp_path)
    for f in (tmp_path / "res" / "v1" / "part2").glob("*.jsonl"):
        _rewrite(f, lambda r: {**r, "setting": {**r["setting"], "replicas": 2}})
    cli.main(["report", *base])
    md = out.read_text()
    assert "replicas is 2, expected 4" in md and "met: **no**" in md


def test_rehearsal_results_are_never_read(tmp_path):
    base, out = setup(tmp_path, part2=False)
    src = tmp_path / "res" / "v1" / "part2-rehearsal"
    for pol in ("RR", "KC", "KP"):
        write(src / f"{pol}.jsonl", [rec("part2", pol, 0, 1000, 900, 0.1)], {"replicas": 4})
    cli.main(["report", *base])
    md = out.read_text()
    assert "Part 2 (GPUs): not run." in md and "met: **no**" in md


def test_part3_arms_from_separate_runs_are_not_comparable(tmp_path):
    base, out = setup(tmp_path)
    f = tmp_path / "res" / "v1" / "part3" / "KC-P.jsonl"
    _rewrite(f, lambda r: {**r, "setting": {**r["setting"], "spend_before": 7.0}})
    cli.main(["report", *base])
    md = out.read_text()
    assert "spend_before differs between files" in md and "met: **no**" in md


def test_part1_file_without_route_timing_is_not_measured(tmp_path):
    base, out = setup(tmp_path, timing=False)
    for f in (tmp_path / "res" / "v1" / "part1").glob("*.jsonl"):
        _rewrite(
            f,
            lambda r: {
                **r,
                "setting": {k: v for k, v in r["setting"].items() if k != "route_timing"},
            },
        )
    cli.main(["report", *base])
    md = out.read_text()
    assert "| KC | 4 | 80.0% | 800 | 1.000 | 1.000 | 1.00 | n/a |" in md


def test_fit_detail_and_conv_collisions_rendered(tmp_path):
    base, out = setup(tmp_path)
    res = tmp_path / "res" / "v1"
    fit = {
        "a": 0.05, "b": 0.0004, "c": 0.03, "r2_prefill": 0.91, "r2_decode": 0.88,
        "prefill_records": 40, "prefill_selection": "RR run at the lowest load seen (0), 40 records",
        "decode_records": 60, "decode_requested_count": 2,
    }  # fmt: skip
    (res / "fit.json").write_text(json.dumps(fit))
    (res / "workload_summary.json").write_text(json.dumps({"kept": 9, "conv_collisions": 2}))
    cli.main(["report", *base])
    md = out.read_text()
    assert "R² 0.9100; records used: RR run at the lowest load seen (0), 40 records" in md
    assert "60 calibration records, 2 of them with the requested output length" in md
    assert "same kvsig `conv` as another kept session's: 2" in md


def _stamp(res, sha):
    """Record `sha` as the workload hash of every result file under `res`."""
    for f in res.rglob("*.jsonl"):
        _rewrite(f, lambda r: {**r, "setting": {**r["setting"], "workload_sha256": sha}})


def test_workload_hash_checked_and_shown(tmp_path):
    base, out = setup(tmp_path)
    res = tmp_path / "res" / "v1"
    (res / "workload_summary.json").write_text(
        json.dumps({"kept": 9, "workload_sha256": "ab" * 32, "working_set_tokens": 360000})
    )
    _stamp(res, "ab" * 32)
    cli.main(["report", *base])
    md = out.read_text()
    assert f"`{'ab' * 32}`. Every result file records this hash." in md
    assert "workload_sha256" not in md.split("Workload build counts:")[1].split("\n")[0]
    # the committed cell's cache is "medium" (120000 tokens), 4 replicas
    assert "3.00x one replica's cache, 0.75x the 4 replicas' caches together" in md
    report = json.loads((res / "report.json").read_text())
    assert report["bar"]["part2"]["status"] != "not comparable"


def test_results_on_another_workload_are_not_comparable(tmp_path):
    base, out = setup(tmp_path)
    res = tmp_path / "res" / "v1"
    (res / "workload_summary.json").write_text(json.dumps({"workload_sha256": "ab" * 32}))
    _stamp(res, "ab" * 32)
    _rewrite(
        res / "part2" / "KC.jsonl",
        lambda r: {**r, "setting": {**r["setting"], "workload_sha256": "cd" * 32}},
    )
    _rewrite(
        res / "part1" / f"{CELL}.jsonl",
        lambda r: {**r, "setting": {**r["setting"], "workload_sha256": None}},
    )
    cli.main(["report", *base])
    bar = json.loads((res / "report.json").read_text())["bar"]
    assert bar["part1"]["status"] == "not comparable"
    assert bar["part2"]["status"] == "not comparable"
    assert bar["part3"]["status"] != "not comparable"
    md = out.read_text()
    assert "another or an unrecorded workload: `part1/" in md and "`part2`" in md


def test_part2_working_set_uses_the_recorded_kv_size(tmp_path):
    base, out = setup(tmp_path)
    res = tmp_path / "res" / "v1"
    (res / "workload_summary.json").write_text(json.dumps({"working_set_tokens": 200000}))
    for f in (res / "part2").glob("*.jsonl"):
        _rewrite(f, lambda r: {**r, "setting": {**r["setting"], "kv_cache_tokens": 100000}})
    cli.main(["report", *base])
    part2 = out.read_text().split("## Part 2")[1].split("## Part 3")[0]
    assert "2.00x one replica's cache, 0.50x the 4 replicas' caches together" in part2


def test_evicted_tokens_column(tmp_path):
    base, out = setup(tmp_path)
    res = tmp_path / "res" / "v1"
    _rewrite(res / "part1" / f"{CELL}.jsonl", lambda r: {**r, "evicted_tokens": 32})
    cli.main(["report", *base])
    md = out.read_text()
    assert "| evicted tokens |" in md
    committed = md.split("## Part 1")[1].split("### Part 1")[0]
    assert "| 128 |" in committed  # 4 KC records x 32
