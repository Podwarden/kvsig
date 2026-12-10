"""`kvbench` command line. Adding a subcommand is one function plus one `register` call."""

from __future__ import annotations

import argparse
import asyncio
import json
import multiprocessing
import os
import sys
import tempfile
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict
from pathlib import Path

import kvsig

from kvbench import datasets, drive_openrouter
from kvbench.drive_vllm import DEFAULT_TIMEOUT_S, ResetError, WarmupError, run_vllm, warm_up
from kvbench.fit import fit_service_detail
from kvbench.metrics import bar, settings_problem, summarize
from kvbench.policies import make
from kvbench.report import render_report
from kvbench.sim import Record, SimSettings, simulate
from kvbench.tokens import Tokenizer, TurnTable, fill_output_tokens
from kvbench.workload import (
    Session,
    apply_length_rule,
    dedupe_by_task,
    gap_sampler,
    malformed,
    read_workload,
    schedule,
    trajectory_to_session,
    workload_sha256,
    write_workload,
)

POLICIES = ("RR", "LL", "HDR", "KC", "KP", "TOK")
SCAFFOLD = "openhands"
DEFAULT_CONFIG = "config/v1.json"

# --- shared helpers ---------------------------------------------------------------------------


def load_config(path: str | Path) -> dict:
    return json.loads(Path(path).read_text())


def results_dir(args: argparse.Namespace, *, provisional: bool = False) -> Path:
    """`<results-dir>/<config name>`; provisional smoke outputs go one level down."""
    d = Path(args.results_dir) / Path(args.config).stem
    return d / "provisional" if provisional else d


def _write_jsonl(path: Path, rows: Iterable[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        for row in rows:
            f.write(json.dumps(row) + "\n")


# --- build-workload ---------------------------------------------------------------------------


def select_sessions(
    rows: Iterable[dict], tok: Tokenizer, cfg: dict, keep: int | None = None
) -> tuple[list[Session], dict]:
    """Convert, dedupe, length-rule and select. Returns the kept sessions and the counts.

    Sessions are visited longest first by last-prompt characters (a cheap proxy, so only the
    visited ones are tokenized); each is length-ruled, then kept if its last prompt still has
    `min_last_prompt_tokens`, until `keep` are kept.
    """
    sel = cfg["selection"]
    keep = sel["keep"] if keep is None else keep
    counts = {"scanned": 0, "malformed": 0, "deduped": 0, "too_short": 0, "truncated": 0}
    sessions = []
    for row in rows:
        counts["scanned"] += 1
        if malformed(row):
            counts["malformed"] += 1
            continue
        sessions.append(
            trajectory_to_session(row, session_id=str(row["trajectory_id"]), scaffold=SCAFFOLD)
        )
    unique = dedupe_by_task(sessions)
    counts["deduped"] = len(sessions) - len(unique)
    unique.sort(key=lambda s: -s.turns[-1].prompt_chars)

    kept: list[Session] = []
    for s in unique:
        if len(kept) >= keep:
            break
        sizes: dict[int, int] = {}

        def count(body: dict, sizes=sizes) -> int:
            return sizes.setdefault(id(body), len(tok.prompt_tokens(body)))

        ruled, affected = apply_length_rule(
            [s],
            max_prompt_tokens=cfg["max_prompt_tokens"],
            rule=cfg["long_sessions"],
            count_tokens=count,
        )
        counts["truncated"] += affected
        if not ruled:
            continue
        last = count(ruled[0].turns[-1].body)
        if last < sel["min_last_prompt_tokens"]:
            counts["too_short"] += 1
            continue
        kept.append(fill_output_tokens(ruled[0], tok))
    counts["kept"] = len(kept)
    counts["conv_collisions"] = conv_collisions(kept)
    return kept, counts


def conv_collisions(sessions: list[Session]) -> int:
    """Sessions whose first turn has the same kvsig `conv` (benchmark key) as another's.

    KC routes such sessions as one conversation; the count is published with the workload.
    """
    convs: Counter[str] = Counter()
    for s in sessions:
        if not s.turns:
            continue
        canon = kvsig.canonicalize(s.turns[0].body, "openai.chat")
        conv = None if canon is None else kvsig.ids(canon, kvsig.TEST_KEY).conv
        if conv is not None:
            convs[conv] += 1
    return sum(n for n in convs.values() if n > 1)


def working_set_tokens(table: TurnTable) -> int:
    """Distinct prompt blocks over every turn of every session, in tokens.

    What the whole workload would occupy in one prefix cache that never evicts (generated
    tokens aside). Compared with a replica's cache size it says how hard eviction must work:
    at or below 1x a single replica could hold everything and routing barely matters.
    """
    distinct: set[int] = set()
    for _, arr in table._entries.values():
        distinct.update(arr.tolist())
    return len(distinct) * table.block


def cmd_build_workload(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    d = cfg["dataset"]
    limit = d["limit"] if args.scan_limit is None else args.scan_limit
    rows = datasets.load(d["name"], d["split"], limit, Path(args.cache_dir))
    tok = Tokenizer(cfg["tokenizer"]["id"], cfg["tokenizer"]["revision"])
    kept, counts = select_sessions(rows, tok, cfg, args.keep)
    out = results_dir(args)
    out.mkdir(parents=True, exist_ok=True)
    write_workload(out / "workload.jsonl", kept)
    summary = {
        **counts,
        "workload_sha256": workload_sha256(out / "workload.jsonl"),
        "working_set_tokens": working_set_tokens(TurnTable.build(kept, tok)),
    }
    (out / "workload_summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary))
    return 0


def _add_build_workload(p: argparse.ArgumentParser) -> None:
    p.add_argument("--scan-limit", type=int, help="override dataset.limit (rows scanned)")
    p.add_argument("--keep", type=int, help="override selection.keep")
    p.add_argument("--cache-dir", default=".cache/hf")


# --- sim --------------------------------------------------------------------------------------


def sweep_cells(cfg: dict, only_committed: bool) -> Iterator[dict]:
    """Settings to run: replicas x cache x rate x output x guard (each runs every policy)."""
    c = cfg["committed"]
    if only_committed:
        yield dict(c)
        return
    for n in cfg["sim"]["replicas"]:
        for cache in cfg["sim"]["cache_tokens"]:
            for rate in cfg["rate_per_s"]:
                for output in ("fixed", "real"):
                    for guard in cfg["guard_sweep"]:
                        yield {
                            "replicas": n,
                            "cache": cache,
                            "rate": rate,
                            "output": output,
                            "guard": guard,
                        }


def cell_name(cell: dict) -> str:
    return f"r{cell['replicas']}_{cell['cache']}_{cell['rate']}_{cell['output']}_g{cell['guard']}"


def run_cell(
    cell: dict,
    sessions: list[Session],
    cfg: dict,
    service: tuple[float, float, float],
    tok,
    table: TurnTable | None = None,
) -> list[Record]:
    """Every policy over one cell. With `table`, nothing is tokenized or hashed (see simulate)."""
    settings = SimSettings(
        replicas=cell["replicas"],
        cache_tokens=cfg["sim"]["cache_tokens"][cell["cache"]],
        max_seqs=cfg["sim"]["max_seqs"],
        a=service[0],
        b=service[1],
        c=service[2],
        output=cell["output"],
        fixed_output_tokens=cfg["fixed_output_tokens"],
    )
    seed = cfg["seed"]
    at = schedule(sessions, rate_per_s=cfg["rate_per_s"][cell["rate"]], seed=seed)
    out: list[Record] = []
    for name in POLICIES:
        policy = make(
            name,
            settings.replicas,
            guard=cell["guard"],
            key=kvsig.TEST_KEY,
            tokenizer=tok,
            token_table=table,
        )
        # a fresh sampler with the same seed: every policy sees the same think times
        gap = gap_sampler(cfg["gap"]["mu"], cfg["gap"]["sigma"], seed)
        out.extend(simulate(at, policy, settings, gap, tok, table=table))
    return out


def _run_and_write(
    cell: dict,
    sessions: list[Session],
    cfg: dict,
    service: tuple[float, float, float],
    tok,
    table: TurnTable | None,
    out: Path,
    setting_extra: dict,
) -> str:
    records = run_cell(cell, sessions, cfg, service, tok, table)
    setting = {
        **cell,
        "cache_tokens": cfg["sim"]["cache_tokens"][cell["cache"]],
        "service": list(service),
        **setting_extra,
    }
    _write_jsonl(
        out / f"{cell_name(cell)}.jsonl", ({**asdict(r), "setting": setting} for r in records)
    )
    return f"{cell_name(cell)}: {len(records)} records"


# per-process state of a sweep worker: the table is loaded once per process, not once per cell
_WORKER: dict = {}


def _load_sessions(path: Path, limit: int | None) -> list[Session]:
    sessions = read_workload(path)
    return sessions if limit is None else sessions[:limit]


def _worker_init(table_path, workload_path, limit, cfg, service, out, setting_extra) -> None:
    """Per process: the table and the workload are read from their files, never pickled over."""
    _WORKER.update(
        table=TurnTable.load(table_path),
        sessions=_load_sessions(workload_path, limit),
        cfg=cfg,
        service=service,
        out=out,
        setting_extra=setting_extra,
    )


def _worker_cell(cell: dict) -> str:
    w = _WORKER
    return _run_and_write(
        cell, w["sessions"], w["cfg"], w["service"], None, w["table"], w["out"], w["setting_extra"]
    )


def cmd_sim(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    provisional = args.service_provisional is not None
    if provisional:
        service = tuple(float(x) for x in args.service_provisional.split(","))
        if len(service) != 3:
            print("--service-provisional takes a,b,c", file=sys.stderr)
            return 2
    else:
        service = tuple(cfg["service"].get(k) for k in "abc") if cfg["service"] else (None,) * 3
        if None in service:
            print(
                "config service is null; fit it or pass --service-provisional a,b,c",
                file=sys.stderr,
            )
            return 2
    jobs = args.jobs if args.jobs is not None else (os.cpu_count() or 1)
    if jobs < 1:
        print("--jobs must be at least 1", file=sys.stderr)
        return 2
    work = results_dir(args)
    workload_path = Path(args.workload) if args.workload else work / "workload.jsonl"
    sessions = _load_sessions(workload_path, args.limit)
    tok = Tokenizer(cfg["tokenizer"]["id"], cfg["tokenizer"]["revision"])
    base = results_dir(args, provisional=provisional)
    service_info = {
        "provisional": provisional,
        "workload_sha256": workload_sha256(workload_path),
        "limit": args.limit,
    }

    if args.timing_pass:
        # the committed cell only, no table: each policy tokenizes and hashes inside `choose`,
        # so route_us is the real per-request routing cost
        extra = {**service_info, "route_timing": "measured"}
        cell = dict(cfg["committed"])
        print(_run_and_write(cell, sessions, cfg, service, tok, None, base / "part1-timing", extra))  # type: ignore[arg-type]
        return 0

    # route_us in the sweep excludes tokenization (TOK reads the table), so it is not comparable
    extra = {**service_info, "route_timing": "precomputed"}
    out = base / "part1"
    cells = list(sweep_cells(cfg, args.only_committed))
    table = TurnTable.build(sessions, tok)
    if jobs == 1 or len(cells) == 1:
        for cell in cells:
            print(_run_and_write(cell, sessions, cfg, service, None, table, out, extra), flush=True)  # type: ignore[arg-type]
        return 0
    with tempfile.TemporaryDirectory() as tmp:
        table_path = Path(tmp) / "table.pkl"
        table.save(table_path)
        # spawn, not fork: tokenizers' threads make forking unsafe
        ctx = multiprocessing.get_context("spawn")
        with ctx.Pool(
            min(jobs, len(cells)),
            _worker_init,
            (table_path, workload_path, args.limit, cfg, service, out, extra),
        ) as pool:
            for line in pool.imap(_worker_cell, cells):
                print(line, flush=True)
    return 0


def _add_sim(p: argparse.ArgumentParser) -> None:
    p.add_argument("--only-committed", action="store_true", help="run just the committed setting")
    p.add_argument(
        "--service-provisional", help="a,b,c seconds; overrides null service, smoke only"
    )
    p.add_argument("--workload", help="workload.jsonl (default: results/<config>/workload.jsonl)")
    p.add_argument("--limit", type=int, help="use only the first N sessions")
    p.add_argument("--jobs", type=int, help="parallel cell processes (default: CPU count)")
    p.add_argument(
        "--timing-pass",
        action="store_true",
        help="run only the committed cell with no precomputed table, into part1-timing/",
    )


# --- fit --------------------------------------------------------------------------------------

NULL_SERVICE = '"service": {"a": null, "b": null, "c": null}'


def _read_dir(d: Path) -> list[Record]:
    """Every record under `d/*.jsonl`."""
    return [r for path in sorted(d.glob("*.jsonl")) for r in read_records(path)]


def cmd_fit(args: argparse.Namespace) -> int:
    """a, b from part 2, c from part2-calibration; written to the config only if all are null.

    The detail (a, b, c, R2, records used, decode_requested_count) goes to results/<cfg>/fit.json.
    """
    path = Path(args.config)
    cfg = load_config(path)
    if any(cfg.get("service", {}).get(k) is not None for k in "abc"):
        print("config service is already set; v1 may change only its null fields", file=sys.stderr)
        return 1
    d = results_dir(args)
    part2, calib = _read_dir(d / "part2"), _read_dir(d / "part2-calibration")
    if not part2 or not calib:
        print(f"need records under {d}/part2 and {d}/part2-calibration", file=sys.stderr)
        return 1
    try:
        fit = fit_service_detail(part2, calib)
    except ValueError as exc:
        print(f"fit failed: {exc}", file=sys.stderr)
        return 1
    print(
        f"a = {fit['a']:.6f} s   b = {fit['b']:.3e} s/token   R2(prefill) = {fit['r2_prefill']:.4f}"
    )
    print(f"c = {fit['c']:.6f} s/token   R2(decode) = {fit['r2_decode']:.4f}")
    print(
        f"prefill fit used: {fit['prefill_selection']}; decode records: {fit['decode_records']}"
        f" ({fit['decode_requested_count']} with the requested, not the server's, token count)"
    )
    text = path.read_text()
    if NULL_SERVICE not in text:
        print(
            f"cannot find the exact text {NULL_SERVICE} in {path}; nothing written",
            file=sys.stderr,
        )
        return 1
    new = json.dumps({k: fit[k] for k in "abc"})
    path.write_text(text.replace(NULL_SERVICE, f'"service": {new}', 1))  # keeps the layout
    after = load_config(path)
    if {**after, "service": None} != {**cfg, "service": None} or any(
        after["service"].get(k) != fit[k] for k in "abc"
    ):
        path.write_text(text)
        print("config changed outside service; original restored", file=sys.stderr)
        return 1
    # the fit's detail (R2, records used) for the report: results/<config>/fit.json
    (d / "fit.json").write_text(json.dumps(fit, indent=2) + "\n")
    return 0


# --- report -----------------------------------------------------------------------------------


def read_records(path: Path) -> list[Record]:
    return read_records_with_setting(path)[0]


def read_records_with_setting(path: Path) -> tuple[list[Record], dict]:
    out, setting = [], {}
    for line in path.read_text().splitlines():
        row = json.loads(line)
        setting = row.pop("setting", None) or setting
        out.append(Record(**row))
    return out, setting


def format_table(summary: dict[str, dict]) -> str:
    cols = ("cached_share", "ttft_p50", "ttft_p95", "imbalance", "route_us_p50", "miss", "overload")

    def f(v) -> str:
        return "-" if v is None else f"{v:.3f}" if isinstance(v, float) else str(v)

    lines = ["policy " + " ".join(f"{c:>13}" for c in cols)]
    lines += [f"{n:<6} " + " ".join(f"{f(s[c]):>13}" for c in cols) for n, s in summary.items()]
    return "\n".join(lines)


def _load_dir(d: Path) -> dict[str, tuple[list[Record], dict]]:
    """`<d>/<name>.jsonl` -> records and setting, by file stem; {} if the directory is absent."""
    return {p.stem: read_records_with_setting(p) for p in sorted(d.glob("*.jsonl"))}


# a part's files must agree on these (route fields such as route_timing may differ)
PART2_SAME = (
    "replicas", "sessions", "served_model", "fixed_output_tokens", "cache", "rate", "output",
    "guard", "timeout_s", "workload_sha256", "kv_cache_tokens",
)  # fmt: skip
PART3_SAME = (
    "providers", "model", "sessions", "rate", "prices", "stop_usd", "spend_before",
    "spend_after", "stopped_by_budget", "stop_reason", "reported_cost_usd", "workload_sha256",
)  # fmt: skip


def cmd_report(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    d = results_dir(args, provisional=args.provisional)
    wl = results_dir(args) / "workload_summary.json"
    workload_counts = json.loads(wl.read_text()) if wl.exists() else None
    # results count only if they ran on the workload that was built (when its hash is known)
    built = (workload_counts or {}).get("workload_sha256")
    same_workload = {"workload_sha256": built} if built else {}
    # part 1: every sweep cell; only files that say their routing time was measured show it
    # (the sweep's route_us skips tokenization for TOK; files without the field are unknown)
    cells: dict[str, tuple[dict, dict]] = {}
    for name, (records, setting) in _load_dir(d / "part1").items():
        summary = summarize(records, setting.get("replicas"))
        if setting.get("route_timing", "unknown") != "measured":
            for s in summary.values():
                s["route_us_p50"] = None
        cells[name] = (summary, setting)
    committed_name = cell_name(cfg["committed"])
    timing = None
    timing_file = d / "part1-timing" / f"{committed_name}.jsonl"
    if timing_file.exists():
        records, setting = read_records_with_setting(timing_file)
        if setting.get("route_timing", "unknown") == "measured":
            timing = summarize(records, setting.get("replicas"))
            if committed_name in cells:
                for name, t in timing.items():
                    if name in cells[committed_name][0]:
                        cells[committed_name][0][name]["route_us_p50"] = t["route_us_p50"]
    report: dict = {"part1": {n: s for n, (s, _) in cells.items()}}

    part2 = None
    part2_problem = None
    files2 = _load_dir(d / "part2")  # never part2-rehearsal or part2-calibration
    if files2:
        recs = [r for rs, _ in files2.values() for r in rs]
        setting2 = next(iter(files2.values()))[1]
        part2_problem = settings_problem(
            {n: st for n, (_, st) in files2.items()},
            PART2_SAME,
            expect={"replicas": cfg["committed"]["replicas"], **same_workload},
        )
        part2 = (summarize(recs, setting2.get("replicas"), pairs=True), setting2)
        report["part2"] = part2[0]
    part3 = None
    part3_problem = None
    files3 = _load_dir(d / "part3")
    if files3:
        part3 = {}
        for recs, setting3 in files3.values():
            n_providers = len(setting3.get("providers") or []) or None
            for arm, s in summarize(recs, n_providers).items():
                part3[arm] = (s, setting3, [r for r in recs if r.policy == arm])
        part3_problem = settings_problem(
            {n: st for n, (_, st) in files3.items()}, PART3_SAME, expect=same_workload
        )
        report["part3"] = {a: v[0] for a, v in part3.items()}

    committed = cells.get(committed_name)
    part1_problem = (
        settings_problem({committed_name: committed[1]}, (), expect=same_workload)
        if committed
        else None
    )
    report["bar"] = bar(
        part2[0] if part2 else None,
        {a: v[0] for a, v in part3.items()} if part3 else None,
        committed[0] if committed else None,
        **cfg["bar"],
        part2_problem=part2_problem,
        part3_problem=part3_problem,
        part1_problem=part1_problem,
    )
    for name, (summary, _) in cells.items():
        print(f"== part1 {name}\n{format_table(summary)}\n")
    print("== bar")
    for k in ("part1", "part2", "part3"):
        print(f"{k}: {json.dumps(report['bar'][k])}")
    print(f"met: {report['bar']['met']}")
    d.mkdir(parents=True, exist_ok=True)
    (d / "report.json").write_text(json.dumps(report, indent=2) + "\n")

    out = Path(args.out) if args.out else None
    if out is None and not args.provisional:
        out = Path(f"REPORT-{Path(args.config).stem}.md")
    if out is not None:
        fit_path = results_dir(args) / "fit.json"
        out.write_text(
            render_report(
                config_name=Path(args.config).stem,
                cfg=cfg,
                verdict=report["bar"],
                part1_cells=cells,
                part1_timing=timing,
                part2=part2,
                part3=part3,
                workload_counts=workload_counts,
                fit=json.loads(fit_path.read_text())
                if fit_path.exists() and not args.provisional
                else None,
                provisional=args.provisional,
            )
        )
        print(f"wrote {out}")
    return 0 if (cells or part2 or part3) else 1


def _add_report(p: argparse.ArgumentParser) -> None:
    p.add_argument("--provisional", action="store_true", help="read results/<config>/provisional")
    p.add_argument("--out", help="report path (default REPORT-<config>.md; none for --provisional)")


# --- run-vllm ---------------------------------------------------------------------------------

VLLM_POLICIES = ("RR", "LL", "KC", "KP", "TOK")


def cmd_run_vllm(args: argparse.Namespace) -> int:
    """Part 2: every policy over real vLLM replicas, same schedule and gaps as the simulator."""
    cfg = load_config(args.config)
    if args.fixed_output_tokens is not None:
        cfg = {**cfg, "fixed_output_tokens": args.fixed_output_tokens}
    endpoints = [e.strip().rstrip("/") for e in args.endpoints.split(",") if e.strip()]
    names = [n.strip() for n in args.policies.split(",") if n.strip()]
    bad = [n for n in names if n not in POLICIES]
    if not endpoints or bad or not names:
        print(f"need --endpoints and --policies from {POLICIES} (bad: {bad})", file=sys.stderr)
        return 2
    committed = cfg["committed"]
    # part2/ holds only runs at the committed replica count (the report reads nothing else);
    # rehearsals and other counts must name their own directory, e.g. part2-rehearsal
    subdir = args.out_subdir
    if subdir is None and len(endpoints) == committed["replicas"]:
        subdir = "part2"
    if subdir is None or (subdir == "part2" and len(endpoints) != committed["replicas"]):
        print(
            f"{len(endpoints)} endpoints, the committed setting has {committed['replicas']}: "
            "results may go to part2/ only at the committed count; pass --out-subdir "
            "(e.g. part2-rehearsal)",
            file=sys.stderr,
        )
        return 2
    work = results_dir(args)
    workload_path = Path(args.workload) if args.workload else work / "workload.jsonl"
    sessions = read_workload(workload_path)
    if args.sessions is not None:
        sessions = sessions[: args.sessions]
    tok = Tokenizer(cfg["tokenizer"]["id"], cfg["tokenizer"]["revision"])
    at = schedule(sessions, rate_per_s=cfg["rate_per_s"][committed["rate"]], seed=cfg["seed"])
    setting = {
        **committed,
        "replicas": len(endpoints),  # endpoints themselves are never written
        "route_timing": "measured",
        "served_model": args.served_model,
        "fixed_output_tokens": cfg["fixed_output_tokens"],
        "timeout_s": args.timeout,
        "sessions": len(sessions),
        "policy_order": names,  # policies run one after another in this order
        "warmup": True,
        "workload_sha256": workload_sha256(workload_path),
        # per replica, from the vLLM startup log ("GPU KV cache size: N tokens"); None if not given
        "kv_cache_tokens": args.kv_cache_tokens,
    }
    out = work / subdir
    try:
        # before the first policy: one request per endpoint, then every cache reset
        asyncio.run(warm_up(endpoints, args.served_model, timeout_s=args.timeout))
    except (WarmupError, ResetError) as exc:
        print(f"aborted before any policy: {exc}", file=sys.stderr)
        return 1
    status = 0
    for name in names:
        policy = make(
            name, len(endpoints), guard=committed["guard"], key=kvsig.TEST_KEY, tokenizer=tok
        )
        try:
            records = asyncio.run(
                run_vllm(
                    endpoints,
                    policy,
                    at,
                    cfg,
                    tok=tok,
                    served_model=args.served_model,
                    timeout_s=args.timeout,
                )
            )
        except ResetError as exc:
            print(f"{name}: aborted: {exc}", file=sys.stderr)
            status = 1
            continue
        except Exception as exc:  # noqa: BLE001 - keep going: the window is fixed
            print(f"{name}: aborted: {type(exc).__name__}: {exc}", file=sys.stderr)
            status = 1
            continue
        _write_jsonl(out / f"{name}.jsonl", ({**asdict(r), "setting": setting} for r in records))
        breakdown = Counter(r.error for r in records if r.error is not None)
        detail = ", ".join(f"{k}={v}" for k, v in sorted(breakdown.items())) or "none"
        print(f"{name}: {len(records)} records, errors: {detail}", flush=True)
    return status


def _add_run_vllm(p: argparse.ArgumentParser) -> None:
    p.add_argument("--endpoints", required=True, help="comma-separated vLLM base URLs")
    p.add_argument("--served-model", required=True, help="model name the servers serve")
    p.add_argument(
        "--kv-cache-tokens",
        type=int,
        help='KV cache size per replica in tokens, from vLLM\'s log ("GPU KV cache size")',
    )
    p.add_argument("--policies", default=",".join(VLLM_POLICIES))
    p.add_argument("--sessions", type=int, help="use only the first N sessions (rehearsals)")
    p.add_argument("--fixed-output-tokens", type=int, help="override cfg fixed_output_tokens")
    p.add_argument(
        "--out-subdir",
        help="under results/<config>/ (default part2, only with the committed replica count)",
    )
    p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S, help="seconds per request")
    p.add_argument("--workload", help="workload.jsonl (default: results/<config>/workload.jsonl)")


# --- run-openrouter ---------------------------------------------------------------------------


def cmd_run_openrouter(args: argparse.Namespace) -> int:
    """Part 3: the arms over OpenRouter providers, concurrently on one schedule, one budget."""
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key:
        print("set OPENROUTER_API_KEY in the environment", file=sys.stderr)
        return 2
    cfg = load_config(args.config)
    arms = [a.strip() for a in args.arms.split(",") if a.strip()]
    bad = [a for a in arms if a not in drive_openrouter.ARMS]
    if not arms or bad:
        print(f"--arms must be from {drive_openrouter.ARMS} (bad: {bad})", file=sys.stderr)
        return 2
    if not cfg["part3"].get("model") or not cfg["part3"].get("providers"):
        print("config part3.model and part3.providers must be set", file=sys.stderr)
        return 2
    if not 0 < args.stop_usd <= drive_openrouter.MAX_STOP_USD:
        print(f"--stop-usd must be in (0, {drive_openrouter.MAX_STOP_USD}]", file=sys.stderr)
        return 2
    work = results_dir(args)
    workload_path = Path(args.workload) if args.workload else work / "workload.jsonl"
    sessions = read_workload(workload_path)
    planned = len(sessions) if args.sessions is None else min(args.sessions, len(sessions))
    sessions = sessions[:planned]
    committed = cfg["committed"]
    at = schedule(sessions, rate_per_s=cfg["rate_per_s"][committed["rate"]], seed=cfg["seed"])
    if args.dry_run:
        arms, at = ["RR-P"], [(0.0, sessions[0])] if sessions else []
    out = work / "part3"

    async def run_all() -> dict:
        # all arms at once on one schedule under one shared budget (ruling R17)
        return await drive_openrouter.run_arms(
            arms,
            at,
            cfg,
            api_key=key,
            stop_usd=args.stop_usd,
            base_url=args.base_url,
            timeout_s=args.timeout,
        )

    try:
        results = asyncio.run(run_all())
    except drive_openrouter.PriceReadError as exc:
        print(f"provider prices unreadable, not starting: {exc}", file=sys.stderr)
        return 1
    status = 0
    for arm, (records, meta) in results.items():
        if args.dry_run:
            est = drive_openrouter.dry_run_estimate(
                records, planned, stop_usd=args.stop_usd, arms=len(drive_openrouter.ARMS)
            )
            print(json.dumps({"dry_run": est, "setting": meta}))
        else:
            setting = {
                **meta,
                "sessions": len(sessions),
                "rate": committed["rate"],
                "workload_sha256": workload_sha256(workload_path),
                # OR and OR-K have no routing of ours to time
                "route_timing": "measured" if arm in ("RR-P", "KC-P") else "none",
            }
            _write_jsonl(out / f"{arm}.jsonl", ({**asdict(r), "setting": setting} for r in records))
        breakdown = Counter(r.error for r in records if r.error is not None)
        detail = ", ".join(f"{k}={v}" for k, v in sorted(breakdown.items())) or "none"
        spent = (
            None
            if meta["spend_after"] is None
            else meta["spend_after"] - (meta["spend_before"] or 0)
        )
        print(
            f"{arm}: {len(records)} records, errors: {detail}, run spend so far {spent} USD",
            file=sys.stderr if args.dry_run else sys.stdout,
            flush=True,
        )
        if meta["stopped_by_budget"]:
            print(f"{arm}: stopped ({meta['stop_reason']})", file=sys.stderr, flush=True)
            status = 1
    return status


def _add_run_openrouter(p: argparse.ArgumentParser) -> None:
    p.add_argument("--arms", default=",".join(drive_openrouter.ARMS))
    p.add_argument("--sessions", type=int, help="use only the first N sessions")
    p.add_argument(
        "--stop-usd", type=float, default=drive_openrouter.DEFAULT_STOP_USD, help="spend cap, <= 50"
    )
    p.add_argument("--dry-run", action="store_true", help="one session, RR-P; print the estimate")
    p.add_argument("--base-url", default=drive_openrouter.DEFAULT_BASE_URL)
    p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S, help="seconds per request")
    p.add_argument("--workload", help="workload.jsonl (default: results/<config>/workload.jsonl)")


# --- registry ---------------------------------------------------------------------------------

COMMANDS: dict[str, tuple[Callable, Callable | None, str]] = {}


def register(name: str, run: Callable, configure: Callable | None = None, help: str = "") -> None:
    COMMANDS[name] = (run, configure, help)


register("build-workload", cmd_build_workload, _add_build_workload, "select and write sessions")
register("sim", cmd_sim, _add_sim, "run the simulator sweep")
register("run-vllm", cmd_run_vllm, _add_run_vllm, "part 2: replay against vLLM replicas")
register("run-openrouter", cmd_run_openrouter, _add_run_openrouter, "part 3: OpenRouter arms")
register("fit", cmd_fit, None, "fit service constants a, b, c from part 2")
register("report", cmd_report, _add_report, "summaries and bar verdict")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="kvbench")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, (run, configure, help) in COMMANDS.items():
        p = sub.add_parser(name, help=help)
        p.add_argument("--config", default=DEFAULT_CONFIG)
        p.add_argument("--results-dir", default="results")
        if configure:
            configure(p)
        p.set_defaults(run=run)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.run(args)


if __name__ == "__main__":
    raise SystemExit(main())
