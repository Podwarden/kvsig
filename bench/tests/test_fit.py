import json
import random
from pathlib import Path

import pytest
from kvbench import cli
from kvbench.fit import fit_service
from kvbench.sim import Record

CONFIG = Path(__file__).parent.parent / "config" / "v1.json"
A, B, C = 0.05, 0.0004, 0.03


def _rec(part, policy, prompt, cached, ttft, total=None, out=None, load=None, i=0):
    return Record(
        part, policy, f"s{i}", i, 0, prompt, cached, ttft, "policy", 0.0, None,
        total_s=total, output_tokens=out, load=load,
    )  # fmt: skip


def synthetic(seed=1):
    rng = random.Random(seed)
    recs, calib = [], []
    for i in range(200):
        prompt = rng.randint(5000, 40000)
        cached = rng.randint(0, prompt - 1)
        ttft = (A + B * (prompt - cached)) * rng.uniform(0.98, 1.02)
        recs.append(_rec("part2", "RR", prompt, cached, ttft, ttft + 16 * C, 16, 0, i))
    for i in range(50):
        prompt = rng.randint(5000, 20000)
        ttft = (A + B * prompt) * rng.uniform(0.98, 1.02)
        calib.append(
            _rec(
                "part2", "RR", prompt, 0, ttft, ttft + 256 * C * rng.uniform(0.98, 1.02), 256, 0, i
            )
        )
    return recs, calib


def close(x, want):
    return abs(x - want) / want < 0.05


def test_fit_recovers_constants():
    recs, calib = synthetic()
    a, b, c = fit_service(recs, calib)
    assert close(a, A) and close(b, B) and close(c, C)


def test_fit_ignores_failures_and_queued_requests():
    recs, calib = synthetic()
    # failed, queued (load > 0) and wildly slow records must not move the fit
    recs.append(_rec("part2", "RR", 20000, 0, None, None, 16, 0, 900))
    recs += [_rec("part2", "RR", 20000, 0, 99.0, 100.0, 16, 3, 901 + i) for i in range(20)]
    a, b, c = fit_service(recs, calib)
    assert close(a, A) and close(b, B) and close(c, C)


def test_fit_falls_back_to_all_records_without_load():
    recs, calib = synthetic()
    recs = [Record(**{**r.__dict__, "load": None}) for r in recs]
    a, b, _ = fit_service(recs, calib)
    assert close(a, A) and close(b, B)


def test_fit_needs_data():
    with pytest.raises(ValueError):
        fit_service([], [])


def _write(path, recs, setting):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        for r in recs:
            f.write(json.dumps({**r.__dict__, "setting": setting}) + "\n")


def test_fit_command_writes_service_once(tmp_path, capsys):
    cfg_path = tmp_path / "v1.json"
    cfg_path.write_text(CONFIG.read_text())
    recs, calib = synthetic()
    res = tmp_path / "res" / "v1"
    _write(res / "part2" / "RR.jsonl", recs, {"replicas": 4})
    _write(res / "part2-calibration" / "RR.jsonl", calib, {"replicas": 1})
    base = ["--config", str(cfg_path), "--results-dir", str(tmp_path / "res")]
    assert cli.main(["fit", *base]) == 0
    out = capsys.readouterr().out
    assert "R2" in out
    cfg = json.loads(cfg_path.read_text())
    assert all(close(cfg["service"][k], v) for k, v in zip("abc", (A, B, C), strict=True))
    assert cfg["bar"] == json.loads(CONFIG.read_text())["bar"]  # nothing else changed
    detail = json.loads((res / "fit.json").read_text())  # persisted for the report
    assert {k: detail[k] for k in "abc"} == cfg["service"]
    for k in ("r2_prefill", "r2_decode", "prefill_selection", "prefill_records",
              "decode_records", "decode_requested_count"):  # fmt: skip
        assert k in detail
    before = cfg_path.read_text()
    assert cli.main(["fit", *base]) == 1  # not null any more: refuses
    assert cfg_path.read_text() == before


def test_fit_uses_the_servers_token_count_not_the_requested_one():
    recs, calib = synthetic()
    # the server stopped at 200 of the 256 requested tokens: time follows the 200
    short = [
        _rec("part2", "RR", r.prompt_tokens, 0, r.ttft_s, r.ttft_s + 200 * C, 200, 0, r.turn)
        for r in calib
    ]
    for r in short:
        r.output_tokens_from_usage = True
    _, _, c = fit_service(recs, short)
    assert close(c, C)
    wrong = [Record(**{**r.__dict__, "output_tokens": 256}) for r in short]
    assert not close(fit_service(recs, wrong)[2], C)  # what the requested count would give


def test_fit_command_refuses_when_null_text_not_found(tmp_path, capsys):
    cfg = json.loads(CONFIG.read_text())
    cfg_path = tmp_path / "v1.json"
    cfg_path.write_text(json.dumps(cfg, indent=2))  # service nulls on separate lines
    recs, calib = synthetic()
    res = tmp_path / "res" / "v1"
    _write(res / "part2" / "RR.jsonl", recs, {"replicas": 4})
    _write(res / "part2-calibration" / "RR.jsonl", calib, {"replicas": 1})
    before = cfg_path.read_text()
    base = ["--config", str(cfg_path), "--results-dir", str(tmp_path / "res")]
    assert cli.main(["fit", *base]) == 1
    assert "cannot find the exact text" in capsys.readouterr().err
    assert cfg_path.read_text() == before
    assert not (res / "fit.json").exists()  # nothing applied, nothing recorded
