import json
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from kvbench import datasets
from kvbench.workload import (
    Session,
    Turn,
    apply_length_rule,
    dedupe_by_task,
    gap_sampler,
    schedule,
    trajectory_to_session,
)
from kvsig import TEST_KEY, canonicalize, ids

FIXTURE = Path(__file__).parent / "fixtures" / "trajectory_small.json"


@pytest.fixture
def traj():
    return json.loads(FIXTURE.read_text())


@pytest.fixture
def session(traj):
    return trajectory_to_session(traj, session_id="s1", scaffold="openhands")


def test_turns_are_prefixes(session):
    assert len(session.turns) == 3
    assert session.task == "example__repo-1"
    assert session.scaffold == "openhands"
    for a, b in zip(session.turns, session.turns[1:], strict=False):
        ma, mb = a.body["messages"], b.body["messages"]
        assert len(ma) < len(mb)
        assert mb[: len(ma)] == ma
    assert [len(t.body["messages"]) for t in session.turns] == [2, 4, 6]
    assert [t.index for t in session.turns] == [0, 1, 2]
    assert all(t.session == "s1" and t.output_tokens == 0 for t in session.turns)
    assert all(t.body["tools"] for t in session.turns)


def test_body_canonicalizes(session):
    convs = set()
    for t in session.turns:
        canon = canonicalize(t.body, "openai.chat")
        assert canon is not None
        convs.add(ids(canon, TEST_KEY).conv)
    assert len(convs) == 1
    assert None not in convs


def test_string_arguments_kept(traj, session):
    want = traj["trajectory"][2]["tool_calls"][0]["function"]["arguments"]
    got = session.turns[1].body["messages"][2]["tool_calls"][0]["function"]["arguments"]
    assert isinstance(got, str)
    assert got == want
    # the null-content assistant message is sent as a client would send it
    assert session.turns[1].body["messages"][2]["content"] is None
    # absent fields are dropped, not sent as null
    assert "name" not in session.turns[0].body["messages"][0]


def _s(task: str, sid: str) -> Session:
    return Session(id=sid, task=task, scaffold="openhands", turns=())


def test_dedupe_by_task():
    out = dedupe_by_task([_s("t1", "a"), _s("t2", "b"), _s("t1", "c")])
    assert [s.id for s in out] == ["a", "b"]


def _count(body: dict) -> int:
    return len(json.dumps(body["messages"]))


def test_length_rule_drop_and_truncate(session):
    limit = session.turns[2].prompt_chars - 1
    assert session.turns[1].prompt_chars <= limit
    out, n = apply_length_rule([session], max_prompt_tokens=limit, rule="drop", count_tokens=_count)
    assert out == [] and n == 1
    out, n = apply_length_rule(
        [session], max_prompt_tokens=limit, rule="truncate", count_tokens=_count
    )
    assert n == 1 and len(out) == 1
    assert out[0].turns == session.turns[:2]
    out, n = apply_length_rule(
        [session], max_prompt_tokens=10**9, rule="truncate", count_tokens=_count
    )
    assert out == [session] and n == 0


def test_length_rule_truncate_drops_session_with_no_turn_left(session):
    out, n = apply_length_rule([session], max_prompt_tokens=1, rule="truncate", count_tokens=_count)
    assert out == [] and n == 1


def test_schedule_seeded(session):
    n = 10_000
    sessions = [session] * n
    a = schedule(sessions, rate_per_s=2.0, seed=7)
    b = schedule(sessions, rate_per_s=2.0, seed=7)
    c = schedule(sessions, rate_per_s=2.0, seed=8)
    assert [t for t, _ in a] == [t for t, _ in b]
    assert [t for t, _ in a] != [t for t, _ in c]
    times = [t for t, _ in a]
    assert times == sorted(times)
    mean_gap = (times[-1] - times[0]) / (n - 1)
    assert abs(mean_gap - 0.5) < 0.05


def test_gap_sampler_seeded():
    a, b = gap_sampler(0.5, 0.8, 3), gap_sampler(0.5, 0.8, 3)
    xs = [a() for _ in range(50)]
    assert xs == [b() for _ in range(50)]
    assert all(x > 0 for x in xs)


def test_turn_is_frozen(session):
    assert isinstance(session.turns[0], Turn)
    with pytest.raises(AttributeError):
        session.turns[0].index = 5  # type: ignore[misc]


def test_load_reads_pinned_revision(tmp_path, monkeypatch, traj):
    pf = tmp_path / "t.parquet"
    rows = [
        {"trajectory_id": f"t{i}", "instance_id": f"i{i}", "trajectory": [{"role": "user"}]}
        for i in range(5)
    ]
    pq.write_table(pa.Table.from_pylist(rows), pf)
    seen = {}

    def fake_download(**kw):
        seen.update(kw)
        return str(pf)

    monkeypatch.setattr(datasets, "hf_hub_download", fake_download)
    out = list(datasets.load("nebius-openhands", "train", 3, tmp_path / "cache"))
    assert [r["trajectory_id"] for r in out] == ["t0", "t1", "t2"]
    assert seen["repo_id"] == "nebius/SWE-rebench-openhands-trajectories"
    assert seen["revision"] == "35455389ab51bf5e2306bfd436ef72d0f98bf882"
    assert seen["repo_type"] == "dataset"
    with pytest.raises(ValueError):
        list(datasets.load("nope", "train", 1, tmp_path))


def test_turn_output_is_assistant_message(traj, session):
    assistants = [m for m in traj["trajectory"] if m["role"] == "assistant"]
    assert len(assistants) == len(session.turns)
    for k, turn in enumerate(session.turns):
        want = {key: v for key, v in assistants[k].items() if v is not None}
        want.setdefault("content", None)
        assert turn.output == want
        if k < len(session.turns) - 1:
            nxt = session.turns[k + 1].body["messages"]
            assert turn.output == nxt[len(turn.body["messages"])]


def test_malformed_detection(traj):
    from kvbench.workload import malformed

    assert not malformed(traj)
    no_role = {**traj, "trajectory": [{"content": "x"}, *traj["trajectory"]]}
    assert malformed(no_role)
    only_first = {**traj, "trajectory": [{"role": "assistant", "content": "a"}]}
    assert malformed(only_first)
    assert malformed({**traj, "trajectory": []})
    assert malformed({"instance_id": "x"})
    assert malformed({k: v for k, v in traj.items() if k != "trajectory_id"})


def test_workload_roundtrip(tmp_path, session):
    from kvbench.workload import read_workload, write_workload

    p = tmp_path / "w.jsonl"
    write_workload(p, [session])
    assert read_workload(p) == [session]


def test_load_zero_limit_does_not_download(tmp_path, monkeypatch):
    def boom(**_):
        raise AssertionError("downloaded")

    monkeypatch.setattr(datasets, "hf_hub_download", boom)
    assert list(datasets.load("nebius-openhands", "train", 0, tmp_path)) == []


def _long_traj(n_turns: int) -> dict:
    msgs = [{"role": "system", "content": "sys-marker-0"}]
    for k in range(n_turns):
        msgs.append({"role": "user", "content": f"user-marker-{k} " + "x " * 20})
        msgs.append({"role": "assistant", "content": f"asst-marker-{k}"})
    return {"trajectory_id": "t", "instance_id": "i", "trajectory": msgs, "tools": [{"t": 1}]}


def test_workload_stores_each_message_once(tmp_path):
    from dataclasses import replace

    from kvbench.workload import read_workload, write_workload

    s = trajectory_to_session(_long_traj(50), session_id="s", scaffold="o")
    s = replace(s, turns=tuple(replace(t, output_tokens=t.index + 1) for t in s.turns))
    p = tmp_path / "w.jsonl"
    write_workload(p, [s])
    text = p.read_text()
    for k in range(50):  # every message once, however many turns carry it
        assert text.count(f'"user-marker-{k} ') == 1
        assert text.count(f'asst-marker-{k}"') == 1
    assert text.count("sys-marker-0") == 1
    back = read_workload(p)
    assert back == [s]
    # turn bodies are slices of one shared message list (the dicts are shared, not copied)
    t0, t9 = back[0].turns[0].body["messages"], back[0].turns[9].body["messages"]
    assert t0[0] is t9[0]


def test_workload_size_is_linear_in_messages(tmp_path):
    from kvbench.workload import write_workload

    sizes = []
    for n in (20, 40, 80):
        p = tmp_path / f"w{n}.jsonl"
        write_workload(p, [trajectory_to_session(_long_traj(n), session_id="s", scaffold="o")])
        sizes.append(p.stat().st_size)
    # doubling the turns about doubles the file (quadratic growth would quadruple it)
    assert sizes[1] / sizes[0] < 2.3 and sizes[2] / sizes[1] < 2.3


def test_workload_roundtrip_of_hand_built_sessions(tmp_path):
    """Sessions whose turns are not prefixes of one list still round-trip exactly."""
    from kvbench.workload import read_workload, write_workload

    a = Turn("x", 0, {"model": "bench", "messages": [{"role": "user", "content": "a"}]}, 1, 5)
    b = Turn("x", 1, {"model": "bench", "messages": [{"role": "user", "content": "b"}]}, 1, 5)
    other = Turn("y", 0, {"model": "m2", "messages": []}, 0, 0, {"role": "assistant"})
    sessions = [Session("x", "x", "t", (a, b)), Session("z", "z", "t", (other,))]
    p = tmp_path / "w.jsonl"
    write_workload(p, sessions)
    assert read_workload(p) == sessions


def test_workload_sha256_is_of_the_file_bytes(tmp_path):
    import hashlib

    from kvbench.workload import workload_sha256

    p = tmp_path / "w.jsonl"
    p.write_bytes(b'{"id": "s"}\n')
    assert workload_sha256(p) == hashlib.sha256(b'{"id": "s"}\n').hexdigest()
