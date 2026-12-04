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


def setup(tmp_path, *, part2=True, part3=True):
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
    timing = [{**r, "route_us": 7.0} for r in rows]
    write(res / "part1-timing" / f"{CELL}.jsonl", timing, {**sim_set, "route_timing": "measured"})
    live = {"replicas": 4, "route_timing": "measured"}
    if part2:
        for pol, cached, ttft in (("RR", 100, 2.0), ("KC", 800, 1.0), ("KP", 700, 1.1)):
            rows = [rec("part2", pol, i, 1000, cached, ttft, replica=i % 4) for i in range(4)]
            rows.append(rec("part2", pol, 8, 1000, None, None, error="500"))
            write(res / "part2" / f"{pol}.jsonl", rows, live)
    if part3:
        arm_set = {"providers": ["ProvA", "ProvB"], "model": "some/open-model"}
        for arm, cost in (("RR-P", 0.10), ("KC-P", 0.05), ("OR", 0.08), ("OR-K", 0.07)):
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
    # part 1 committed: KC share 0.8 vs RR 0.1; routing time from the timing pass (7 us)
    assert "80.0%" in md and "10.0%" in md and "7.0" in md
    # part 2: share gain 70 points, ttft ratio 0.5 -> pass; one error counted
    assert "pass" in md
    # part 3: 0.15 vs 0.30 on the shared pairs: ratio 0.5
    assert "0.5" in md and "ProvA" in md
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


def test_report_sweep_tables_and_sweep_route_us_is_na(tmp_path):
    base, out = setup(tmp_path)
    cli.main(["report", *base])
    md = out.read_text()
    assert "r2" not in md or "n/a" in md
    assert "| 2 | small |" in md  # sweep row for the second cell
