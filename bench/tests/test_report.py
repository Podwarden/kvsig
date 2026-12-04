import json
from pathlib import Path

from kvbench import cli

CONFIG = Path(__file__).parent.parent / "config" / "v1.json"
CELL = cli.cell_name(json.loads(CONFIG.read_text())["committed"])


def rec(part, policy, i, prompt, cached, ttft, replica=0, reason="policy", error=None, cost=None):
    return {
        "part": part, "policy": policy, "session": f"s{i}", "turn": i, "replica": replica,
        "prompt_tokens": prompt, "cached_tokens": cached, "ttft_s": ttft, "reason": reason,
        "route_us": 5.0, "error": error, "cost_usd": cost, "predicted_tokens": None,
    }  # fmt: skip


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
    live = {"replicas": 4, "route_timing": "measured"}  # part 2 setting
    if part2:
        for pol, cached, ttft in (("RR", 100, 2.0), ("KC", 800, 1.0), ("KP", 700, 1.1)):
            rows = [rec("part2", pol, i, 1000, cached, ttft, replica=i % 4) for i in range(4)]
            rows.append(rec("part2", pol, 8, 1000, None, None, error="500"))
            write(res / "part2" / f"{pol}.jsonl", rows, live)
    if part3:
        for arm, cost in (("RR-P", 0.10), ("KC-P", 0.05), ("OR", 0.08), ("OR-K", 0.07)):
            arm_set = {"providers": ["ProvA", "ProvB"], "model": "some/open-model"}
            arm_set["route_timing"] = "measured" if arm in ("RR-P", "KC-P") else "none"
            rows = [
                rec("part3", arm, i, 1000, 500, 0.5, replica=i % 2, cost=cost) for i in range(3)
            ]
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
    assert "share gain 70.0 points; TTFT ratio 0.500 | pass |" in md
    # part 3: cost on the shared pairs, ratio 0.5, providers per arm; OR arms have no routing time
    assert "| KC-P | 3 | 0 | 0.150000 | n/a | 0 |" in md
    assert "KC-P 0.150000 USD vs RR-P 0.300000 USD; ratio 0.500; 3 pairs | pass |" in md
    assert "| RR-P | ProvA: 2, ProvB: 1 |" in md
    assert "| KC-P | 3 | 50.0% | 1500 | 0.500 | 0.500 | 1.33 | 5.0 |" in md
    assert "| OR | 3 | 50.0% | 1500 | 0.500 | 0.500 | 1.33 | n/a |" in md
    assert "| Part 1 (simulation): best of KC/KP" in md and "| pass |" in md
    assert "met: **yes**" in md
    for caveat in (
        "single-lane",
        "serialized",
        "private traffic",
        "router's own history",
        "OpenRouter",
    ):
        assert caveat in md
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
