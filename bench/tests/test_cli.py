import json
from pathlib import Path

import pytest
from kvbench import cli
from kvbench.tokens import Tokenizer
from kvbench.workload import read_workload
from tokenizers import Tokenizer as HFTokenizer
from tokenizers import models, pre_tokenizers, trainers

CONFIG = Path(__file__).parent.parent / "config" / "v1.json"
TEMPLATE = (
    "{%- for m in messages -%}<|{{ m.role }}|> {{ m.content or '' }}\n{%- endfor -%}"
    "{%- if add_generation_prompt %}<|assistant|>{% endif -%}"
)


@pytest.fixture(scope="module")
def tok(tmp_path_factory):
    words = " ".join(f"w{i}" for i in range(2000)) + " " + TEMPLATE
    hf = HFTokenizer(models.WordLevel(unk_token="[UNK]"))
    hf.pre_tokenizer = pre_tokenizers.Whitespace()
    hf.train_from_iterator([words], trainers.WordLevelTrainer(special_tokens=["[UNK]"]))
    path = tmp_path_factory.mktemp("tok") / "tokenizer.json"
    hf.save(str(path))
    return Tokenizer.from_files(path, TEMPLATE)


def row(i, task=None, n_turns=3, words=40, base=0):
    msgs = [{"role": "system", "content": "w1"}]
    for k in range(n_turns):
        msgs.append({"role": "user", "content": " ".join(f"w{base + j}" for j in range(words))})
        msgs.append({"role": "assistant", "content": f"w{k}"})
    return {"trajectory_id": f"t{i}", "instance_id": task or f"task{i}", "trajectory": msgs}


CFG = {
    "selection": {"order": "longest_first", "min_last_prompt_tokens": 100, "keep": 2},
    "max_prompt_tokens": 400,
    "long_sessions": "truncate",
}


def test_config_v1_values():
    cfg = cli.load_config(CONFIG)
    assert cfg["guard"] == 2.0 and cfg["guard_sweep"] == [1.5, 2.0, 3.0]
    assert cfg["gap"] == {"mu": 1.9777, "sigma": 0.7038}
    assert cfg["dataset"]["revision"] == "35455389ab51bf5e2306bfd436ef72d0f98bf882"
    assert cfg["tokenizer"]["revision"] == "b968826d9c46dd6066d109eabc6255188de91218"
    assert cfg["bar"] == {"share_points": 0.15, "ttft_drop": 0.2, "cost_drop": 0.2}
    assert cfg["part2"]["model"] is None and cfg["part3"]["model"] is None
    assert cfg["part3"]["providers"] is None
    assert cfg["committed"]["replicas"] == 4


def test_select_counts_skips_malformed_and_dedupes(tok):
    rows = [
        row(1, words=40),
        {"trajectory_id": "bad", "instance_id": "b", "trajectory": [{"content": "x"}]},
        row(2, task="task1", words=60),  # duplicate task
        row(3, words=60),
        row(4, words=5),  # too short
        row(5, words=45),
    ]
    kept, counts = cli.select_sessions(rows, tok, CFG)
    assert counts["scanned"] == 6 and counts["malformed"] == 1 and counts["deduped"] == 1
    assert counts["kept"] == len(kept) == 2
    assert [s.id for s in kept] == ["t3", "t5"]  # longest first, capped at keep
    assert all(t.output_tokens > 0 for s in kept for t in s.turns)


def test_select_too_short_and_truncated(tok):
    cfg = {**CFG, "selection": {**CFG["selection"], "keep": 10}, "max_prompt_tokens": 150}
    _, counts = cli.select_sessions([row(1, words=60), row(2, words=3)], tok, cfg)
    assert counts["too_short"] >= 1
    assert counts["truncated"] >= 1


def test_sweep_cells():
    cfg = cli.load_config(CONFIG)
    assert list(cli.sweep_cells(cfg, True)) == [cfg["committed"]]
    assert len(list(cli.sweep_cells(cfg, False))) == 3 * 3 * 2 * 2 * 3


def test_sim_and_report_roundtrip(tok, tmp_path, monkeypatch, capsys):
    cfg = cli.load_config(CONFIG)
    sessions, _ = cli.select_sessions(
        [row(i, words=60, base=100 * i) for i in range(4)],
        tok,
        {**CFG, "selection": {**CFG["selection"], "keep": 4}},
    )
    cfg["sim"]["cache_tokens"]["medium"] = 4000
    cfg_path = tmp_path / "v1.json"
    cfg_path.write_text(json.dumps(cfg))
    work = tmp_path / "res" / "v1"
    work.mkdir(parents=True)
    from kvbench.workload import write_workload

    write_workload(work / "workload.jsonl", sessions)
    monkeypatch.setattr(cli, "Tokenizer", lambda *_: tok)
    base = ["--config", str(cfg_path), "--results-dir", str(tmp_path / "res")]

    assert cli.main(["sim", *base, "--only-committed"]) == 2  # service is null
    assert (
        cli.main(["sim", *base, "--only-committed", "--service-provisional", "0.05,0.0002,0.02"])
        == 0
    )
    out = tmp_path / "res" / "v1" / "provisional" / "part1"
    assert [p.name for p in out.glob("*.jsonl")] == [cli.cell_name(cfg["committed"]) + ".jsonl"]
    assert not (tmp_path / "res" / "v1" / "part1").exists()

    assert cli.main(["report", *base, "--provisional"]) == 0
    text = capsys.readouterr().out
    assert "met: False" in text and "part2: " in text and "not run" in text
    report = json.loads((tmp_path / "res" / "v1" / "provisional" / "report.json").read_text())
    assert set(report["part1"][cli.cell_name(cfg["committed"])]) == set(cli.POLICIES)
    assert read_workload(work / "workload.jsonl")


def test_registry_adds_subcommand_in_one_call():
    cli.register("noop", lambda a: 7, None, "test")
    try:
        assert cli.main(["noop"]) == 7
    finally:
        del cli.COMMANDS["noop"]


def _sweep_setup(tok, tmp_path, monkeypatch):
    cfg = cli.load_config(CONFIG)
    sessions, _ = cli.select_sessions(
        [row(i, words=60, base=100 * i) for i in range(4)],
        tok,
        {**CFG, "selection": {**CFG["selection"], "keep": 4}},
    )
    cfg["sim"]["cache_tokens"] = {"small": 1500, "medium": 4000, "large": 9000}
    cfg["sim"]["replicas"] = [2, 3]
    cfg["guard_sweep"] = [1.5, 2.0]
    cfg_path = tmp_path / "v1.json"
    cfg_path.write_text(json.dumps(cfg))
    work = tmp_path / "res" / "v1"
    work.mkdir(parents=True)
    from kvbench.workload import write_workload

    write_workload(work / "workload.jsonl", sessions)
    monkeypatch.setattr(cli, "Tokenizer", lambda *_: tok)
    return cfg, ["--config", str(cfg_path), "--results-dir", str(tmp_path / "res")]


def _rows(d):
    out = {}
    for p in sorted(d.glob("*.jsonl")):
        out[p.name] = [
            {**json.loads(line), "route_us": None} for line in p.read_text().splitlines()
        ]
    return out


def test_jobs_do_not_change_results(tok, tmp_path, monkeypatch):
    cfg, base = _sweep_setup(tok, tmp_path, monkeypatch)
    svc = ["--service-provisional", "0.05,0.0002,0.02"]
    for jobs, name in ((1, "j1"), (2, "j2")):
        res = tmp_path / name
        b = ["--config", base[1], "--results-dir", str(res)]
        (res / "v1").mkdir(parents=True)
        (res / "v1" / "workload.jsonl").write_bytes(
            (tmp_path / "res" / "v1" / "workload.jsonl").read_bytes()
        )
        assert cli.main(["sim", *b, *svc, "--jobs", str(jobs)]) == 0
    a = _rows(tmp_path / "j1" / "v1" / "provisional" / "part1")
    c = _rows(tmp_path / "j2" / "v1" / "provisional" / "part1")
    assert len(a) == 2 * 3 * 2 * 2 * 2
    assert a == c
    first = next(iter(a.values()))[0]
    assert first["setting"]["route_timing"] == "precomputed"


def test_timing_pass_and_report(tok, tmp_path, monkeypatch, capsys):
    cfg, base = _sweep_setup(tok, tmp_path, monkeypatch)
    svc = ["--service-provisional", "0.05,0.0002,0.02"]
    assert cli.main(["sim", *base, *svc, "--only-committed", "--jobs", "1"]) == 0
    assert cli.main(["sim", *base, *svc, "--timing-pass"]) == 0
    root = tmp_path / "res" / "v1" / "provisional"
    name = cli.cell_name(cfg["committed"]) + ".jsonl"
    assert [p.name for p in (root / "part1-timing").glob("*.jsonl")] == [name]
    sweep = _rows(root / "part1")[name]
    timed = _rows(root / "part1-timing")[name]
    for x, y in zip(sweep, timed, strict=True):
        assert {k: v for k, v in x.items() if k != "setting"} == {
            k: v for k, v in y.items() if k != "setting"
        }
    assert timed[0]["setting"]["route_timing"] == "measured"

    assert cli.main(["report", *base, "--provisional"]) == 0
    rep = json.loads((root / "report.json").read_text())
    cell = rep["part1"][cli.cell_name(cfg["committed"])]
    assert all(s["route_us_p50"] is not None for s in cell.values())


def test_report_without_timing_pass_has_no_route_us(tok, tmp_path, monkeypatch):
    cfg, base = _sweep_setup(tok, tmp_path, monkeypatch)
    svc = ["--service-provisional", "0.05,0.0002,0.02"]
    assert cli.main(["sim", *base, *svc, "--only-committed", "--jobs", "1"]) == 0
    assert cli.main(["report", *base, "--provisional"]) == 0
    root = tmp_path / "res" / "v1" / "provisional"
    rep = json.loads((root / "report.json").read_text())
    cell = rep["part1"][cli.cell_name(cfg["committed"])]
    assert all(s["route_us_p50"] is None for s in cell.values())


def test_sweep_workers_load_the_workload_from_its_path(tok, tmp_path, monkeypatch):
    """No session crosses the process boundary: each worker reads the workload file once."""
    cfg, base = _sweep_setup(tok, tmp_path, monkeypatch)
    seen = {}

    class InlinePool:
        def __init__(self, n, init, initargs):
            seen["initargs"] = initargs
            init(*initargs)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def imap(self, fn, cells):
            return map(fn, cells)

    class Ctx:
        Pool = InlinePool

    monkeypatch.setattr(cli.multiprocessing, "get_context", lambda kind: Ctx())
    svc = ["--service-provisional", "0.05,0.0002,0.02"]
    assert cli.main(["sim", *base, *svc, "--jobs", "2", "--limit", "3"]) == 0
    from kvbench.workload import Session

    def has_session(x):
        if isinstance(x, Session):
            return True
        return isinstance(x, list | tuple) and any(has_session(y) for y in x)

    assert not any(has_session(a) for a in seen["initargs"])
    assert len(cli._WORKER["sessions"]) == 3  # --limit applied in the worker


def test_select_counts_conv_collisions(tok):
    cfg = {**CFG, "selection": {**CFG["selection"], "keep": 10}}
    # t1 and t2 open with the same messages (different tasks): one kvsig conv between them
    rows = [row(1, words=60), row(2, words=60), row(3, words=60, base=500)]
    kept, counts = cli.select_sessions(rows, tok, cfg)
    assert len(kept) == 3
    assert counts["conv_collisions"] == 2
    _, counts = cli.select_sessions([row(1, words=60), row(3, words=60, base=500)], tok, cfg)
    assert counts["conv_collisions"] == 0


def test_working_set_counts_distinct_blocks(tok):
    from kvbench.tokens import TurnTable

    sessions, _ = cli.select_sessions(
        [row(i, words=60, base=100 * i) for i in range(2)],
        tok,
        {**CFG, "selection": {**CFG["selection"], "keep": 2}},
    )
    table = TurnTable.build(sessions, tok)
    distinct = set()
    for s in sessions:
        for k in range(len(s.turns)):
            distinct.update(table.get(s.id, k)[1].tolist())
    assert cli.working_set_tokens(table) == len(distinct) * table.block
    # later turns extend earlier ones, so the working set is far below the sum of prompts
    total = sum(table.get(s.id, k)[0] for s in sessions for k in range(len(s.turns)))
    assert cli.working_set_tokens(table) < total
